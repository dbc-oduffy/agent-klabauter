"""Two runs insert after the same line: each run's own image holds its own lines, where the file has them."""

from __future__ import annotations

from coordinator_core.ops.dispatch_emit import own_delta_live as odl, own_delta_peer_claims, parted_inserts

PATH = "pkg/shared.py"
BASE = "base = 0\n"


def _edit(old: str, new: str) -> dict:
    return {"path": PATH, "kind": "edit", "old": old, "new": new, "replace_all": False}


MINE = _edit(BASE, BASE + "mine = 1\n")


def _image(tmp_path, head: str, tree: str, entries=(MINE,), base=None):
    return odl._journal_image(
        tmp_path, PATH, head.encode(), list(entries), tree.encode(), None, None if base is None else base.encode(),
    )[0]


def test_after_the_other_run_landed_my_line_lands_below_its_line_as_in_the_file(tmp_path):
    head = BASE + "theirs = 1\n"
    tree = head + "mine = 1\n"
    assert _image(tmp_path, head, tree, base=BASE) == tree.encode()


def test_without_a_recorded_base_a_line_away_from_its_anchor_is_not_claimed():
    head = (BASE + "theirs = 1\n").encode()
    assert parted_inserts.image(head, [MINE], head + b"mine = 1\n") is None


def test_before_the_other_run_lands_my_image_holds_only_my_line(tmp_path):
    assert _image(tmp_path, BASE, BASE + "theirs = 1\nmine = 1\n") == (BASE + "mine = 1\n").encode()


def test_an_insert_head_already_holds_is_not_added_twice(tmp_path):
    head = BASE + "mine = 1\n"
    assert _image(tmp_path, head, head + "theirs = 1\n") == head.encode()


def test_the_same_line_elsewhere_in_head_is_not_this_insert(tmp_path):
    head = "def f():\n    pass\ndef g():\n    log()\n"
    tree = "def f():\n    log()\n    pass\ndef g():\n"  # a peer took g()'s line out, uncommitted
    entry = _edit("def f():\n", "def f():\n    log()\n")
    assert _image(tmp_path, head, tree, [entry], head) == (
        "def f():\n    log()\n    pass\ndef g():\n    log()\n").encode()


def test_an_insert_head_holds_beside_a_repeated_line_is_not_added_twice(tmp_path):
    head = "x = 1\na = 1\nlog()\ny = 1\na = 1\n"
    entry = _edit("x = 1\na = 1\n", "x = 1\na = 1\nlog()\n")
    assert _image(tmp_path, head, head, [entry]) == head.encode()
    assert _image(tmp_path, head, head, [entry], head) == head.encode()


def test_an_insert_that_was_undone_is_not_brought_back(tmp_path):
    assert _image(tmp_path, BASE, BASE + "theirs = 1\n") == BASE.encode()


def test_a_second_copy_of_a_line_head_has_once_is_still_mine(tmp_path):
    entry = _edit("mine = 1\n", "mine = 1\nmine = 1\n")
    head = BASE + "mine = 1\n"
    assert _image(tmp_path, head, head + "mine = 1\n", [entry]) == (head + "mine = 1\n").encode()


def test_a_line_the_run_moved_is_not_lost(tmp_path):
    head = "import os\nimport sys\nx = 1\n"
    tree = "import sys\nx = 1\nimport os\n"
    entries = [_edit("import os\nimport sys\n", "import sys\n"), _edit("x = 1\n", "x = 1\nimport os\n")]
    assert _image(tmp_path, head, tree, entries) == tree.encode()


def test_an_undone_insert_stays_undone_when_the_line_appears_elsewhere():
    entry = _edit("a = 1\n", "a = 1\nimport os\n")
    assert parted_inserts.image(b"a = 1\nb = 1\n", [entry], b"a = 1\nb = 1\nimport os\n") is None
    head = b"a = 1\nnew = 1\nb = 1\n"
    assert parted_inserts.image(head, [entry], head + b"import os\n", b"a = 1\nb = 1\n") is None


def test_a_line_that_stands_twice_is_left_to_the_replay_rules():
    entry = _edit("def f():\n", "def f():\n    return None\n")
    tree = b"def f():\n    x = 1\n    return None\ndef g():\n    return None\n"
    assert parted_inserts.image(b"def f():\ndef g():\n", [entry], tree) is None


def test_replace_all_and_whole_writes_are_left_to_the_replay_rules():
    tree = (BASE + "theirs = 1\nmine = 1\n").encode()
    assert parted_inserts.image(BASE.encode(), [{**MINE, "replace_all": True}], tree) is None
    assert parted_inserts.image(BASE.encode(), [{**MINE, "kind": "write"}], tree) is None


def test_an_edit_text_without_its_final_newline_lands_too(tmp_path):
    entry = _edit("base = 0", "base = 0\nmine = 1")
    head = BASE + "theirs = 1\n"
    tree = head + "mine = 1\n"
    assert _image(tmp_path, head, tree, [entry], BASE) == tree.encode()
    assert _image(tmp_path, BASE, tree, [entry], BASE) == (BASE + "mine = 1\n").encode()


def test_two_own_inserts_keep_the_file_order_and_leave_a_strangers_line_out():
    entries = [_edit("a = 1\n", "a = 1\none = 1\n"), _edit("one = 1\n", "one = 1\ntwo = 1\n")]
    tree = b"a = 1\nstranger = 1\none = 1\ntwo = 1\nb = 1\n"
    assert parted_inserts.image(b"a = 1\nb = 1\n", entries, tree) == b"a = 1\none = 1\ntwo = 1\nb = 1\n"


def test_an_insert_before_the_first_line_and_a_function_between_blank_lines():
    top = _edit("a = 1\n", "import os\na = 1\n")
    assert parted_inserts.image(b"a = 1\n", [top], b"import os\nimport re\na = 1\n") == b"import os\na = 1\n"
    func = _edit("x = 1\n\n", "x = 1\n\ndef mine():\n    pass\n\n")
    tree = b"x = 1\n\ndef theirs():\n    pass\n\ndef mine():\n    pass\n\ny = 1\n"
    head = b"x = 1\n\ndef theirs():\n    pass\n\ny = 1\n"
    assert parted_inserts.image(head, [func], tree, b"x = 1\n\ny = 1\n") == tree


def test_a_crlf_head_answers_in_lf(tmp_path):
    head = (BASE + "theirs = 1\n").replace("\n", "\r\n").encode()
    tree = (BASE + "theirs = 1\nmine = 1\n").encode()
    assert parted_inserts.image(head, [MINE], tree, BASE.replace("\n", "\r\n").encode()) == tree


def test_a_last_line_without_a_newline_is_left_to_the_replay_rules():
    assert parted_inserts.image(b"base = 0", [MINE], b"base = 0\ntheirs = 1\nmine = 1\n") is None


def test_only_a_pure_insertion_has_blocks():
    assert [b for b, _x, _y in parted_inserts.inserted("a\nb\n", "a\nx\nb\ny\n")] == [[b"x\n"], [b"y\n"]]
    for old, new in (("a\n", "b\n"), ("a\nb\n", "a\n"), ("", "a\n"), ("a\n", "a\n\n")):
        assert parted_inserts.inserted(old, new) == []


def test_a_block_split_by_the_runs_own_later_edit_is_not_read_as_undone():
    entries = [_edit("a = 1\n", "a = 1\ndef f():\n    pass\n"), _edit("def f():\n", "def f():\n    x()\n")]
    tree = b"a = 1\ndef f():\n    x()\n    pass\nnew = 1\n"
    assert parted_inserts.image(b"a = 1\nnew = 1\n", entries, tree, b"a = 1\n") is None


def test_a_repeated_anchor_or_a_part_of_a_line_proves_no_place():
    entry = _edit("}\n", "}\nlog()\n")
    head = b"{\n}\nnew = 1\n{\n}\n"
    assert parted_inserts.image(head, [entry], head + b"log()\n", b"{\n}\n{\n}\n") is None
    entry = _edit("a = 1\n", "a = 1\nimport os\n")
    assert parted_inserts.image(b"data = 1\nz = 1\n", [entry], b"data = 1\nimport os\nz = 1\n", b"z = 1\n") is None


def test_an_anchor_head_rewrote_is_left_to_the_replay_rules():
    entry = _edit("a = 1\nend = 1\n", "a = 1\nmine = 1\nend = 1\n")
    base, tree = b"a = 1\nend = 1\n", b"a = 1\nmine = 1\nend = 1\n"
    assert parted_inserts.image(b"a = 2\nend = 1\n", [entry], tree, base) is None


def _peer_lines(tree: str, later=()) -> set:
    found: set = set()
    own_delta_peer_claims._locate_parted(
        tree.encode(), BASE.encode(), BASE.encode(), (BASE + "theirs = 1\n").encode(), later, "p", found)
    return found


def test_a_peers_parted_line_is_the_peers_only_while_it_is_sure():
    tree = BASE + "mine = 1\ntheirs = 1\n"
    assert _peer_lines(tree) == {(2, 3, "p")}
    assert not _peer_lines(tree + "theirs = 1\n"), "it stands twice"
    assert not _peer_lines("theirs = 1\n" + BASE), "not at its place"
    assert not _peer_lines(tree, [((BASE + "theirs = 1\n").encode(), BASE.encode())]), "the peer took it out again"
