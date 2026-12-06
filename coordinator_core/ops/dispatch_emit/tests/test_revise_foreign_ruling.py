from coordinator_core.ops.dispatch_emit.revise_foreign_ruling import parse_revise_ruling

FILE = "coordinator/bin/tests/test_unimatrix_install.py"
NOTE_2BD966 = (
    "EM diagnosis of the review_blocked halt: the 13 test_codex_footer_* and "
    "test_codex_personal_status_widgets reds are not this run's. Run 8f29c8 (Codex footer) "
    "added those test hunks to test_unimatrix_install.py. Leave the footer hunks in the "
    "worktree for 8f29c8, and count those 13 nodes as sibling_owned, not owned_red."
)
FOOTERS = [f"{FILE}::test_codex_footer_case_{i}" for i in range(12)]
FAILING = FOOTERS + [f"{FILE}::test_codex_personal_status_widgets"]
OWN = f"{FILE}::test_grok_skill_seed"


def test_2bd966_note_rules_all_footer_and_status_nodes():
    got = parse_revise_ruling([NOTE_2BD966], FAILING + [OWN])
    assert set(got) == set(FAILING)
    assert set(got.values()) == {"8f29c8"}


def test_unnamed_own_red_is_not_ruled():
    assert OWN not in parse_revise_ruling([NOTE_2BD966], [OWN])


def test_note_without_ruling_words_rules_nothing():
    note = "test_codex_footer_* look flaky, please investigate"
    assert parse_revise_ruling([note], FAILING) == {}


def test_retracted_dict_note_is_skipped_and_live_dict_counts():
    retracted = {"note": NOTE_2BD966, "retracted": True}
    live = {"note": NOTE_2BD966}
    assert parse_revise_ruling([retracted], FAILING) == {}
    assert set(parse_revise_ruling([retracted, live], FAILING)) == set(FAILING)


def test_exact_node_id_and_parametrized_id():
    param = f"{FILE}::test_x[a-b]"
    note = f"sibling_owned: {param}"
    assert parse_revise_ruling([note], [param, OWN]) == {param: ""}


def test_file_token_rules_every_node_in_that_file():
    note = "sibling_owned: everything red in test_unimatrix_install.py"
    got = parse_revise_ruling([note], FAILING + ["other/tests/test_y.py::test_z"])
    assert set(got) == set(FAILING)


def test_file_prefix_glob_is_scoped_to_the_file():
    other = "pkg/test_other.py::test_codex_footer_a"
    note = f"not this run's: {FILE}::test_codex_footer_*"
    got = parse_revise_ruling([note], FOOTERS + [other])
    assert set(got) == set(FOOTERS)


def test_match_only_against_failing():
    assert parse_revise_ruling([NOTE_2BD966], []) == {}
    assert parse_revise_ruling([], FAILING) == {}


def test_bare_glob_star_alone_rules_nothing():
    assert parse_revise_ruling(["sibling_owned: *"], FAILING) == {}


def test_prose_word_equal_to_a_test_name_rules_nothing():
    failing = ["pkg/tests/test_a.py::widgets", "pkg/tests/test_a.py::test_real"]
    note = "sibling_owned: the widgets are not this run's"
    assert parse_revise_ruling([note], failing) == {}
    note = "sibling_owned: test_real is not this run's"
    assert set(parse_revise_ruling([note], failing)) == {failing[1]}
