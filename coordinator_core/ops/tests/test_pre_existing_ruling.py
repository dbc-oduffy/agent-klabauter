from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import run_notes
from coordinator_core.ops.pre_existing_ruling import PRE_EXISTING_FILE, ruled_pre_existing

RUN = "ask-20261112T000000-aaaaaa"
PREV = "ask-20261111T000000-bbbbbb"
T = "pkg/test_x.py::test_a"


def _dir(repo, run) -> Path:
    d = rl.run_dir(repo, run)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _notes(repo, run, notes) -> Path:
    p = _dir(repo, run) / rl.NOTES_FILE
    p.write_text("".join(json.dumps({"note": n, "at": f"2026-11-12T10:0{i}:00Z"}) + "\n" for i, n in enumerate(notes)), encoding="utf-8")
    return p


def test_nothing_recorded_is_empty(tmp_path: Path) -> None:
    assert ruled_pre_existing(tmp_path, RUN, [T]) == {}


def test_structured_rows_rule_only_failing_ids_and_skip_malformed(tmp_path: Path) -> None:
    rows = [{"nodeid": T, "reason": "red at base", "at": "x"}, {"nodeid": "other.py::t", "reason": "r"}, ["bad"]]
    (_dir(tmp_path, RUN) / PRE_EXISTING_FILE).write_text("\n".join(json.dumps(r) for r in rows) + "\n{nope\n", encoding="utf-8")
    assert ruled_pre_existing(tmp_path, RUN, [T, "unruled.py::t"]) == {T: "red at base"}


def test_live_note_with_word_and_id_rules_it(tmp_path: Path) -> None:
    _notes(tmp_path, RUN, [f"{T} is pre-existing at base, do not revert"])
    assert list(ruled_pre_existing(tmp_path, RUN, [T])) == [T]
    _notes(tmp_path, RUN, [f"{T} is PRE_EXISTING"])
    assert list(ruled_pre_existing(tmp_path, RUN, [T])) == [T]


def test_note_without_ruling_word_does_not_rule(tmp_path: Path) -> None:
    _notes(tmp_path, RUN, [f"please look at {T}"])
    assert ruled_pre_existing(tmp_path, RUN, [T]) == {}


def test_retracted_note_excluded(tmp_path: Path) -> None:
    p = _notes(tmp_path, RUN, [f"{T} pre-existing"])
    with p.open("ab") as fh:
        fh.write(run_notes.retraction_line("N1", "wrong", "2026-11-12T11:00:00Z", "em"))
    assert ruled_pre_existing(tmp_path, RUN, [T]) == {}


def test_id_is_a_whole_token_both_ways(tmp_path: Path) -> None:
    _notes(tmp_path, RUN, ["pkg/test_x.py::test_ab is pre-existing"])
    assert ruled_pre_existing(tmp_path, RUN, ["pkg/test_x.py::test_a"]) == {}
    assert list(ruled_pre_existing(tmp_path, RUN, ["pkg/test_x.py::test_ab"])) == ["pkg/test_x.py::test_ab"]
    _notes(tmp_path, RUN, ["pkg/test_x.py::test_a, pkg/test_x.py::test_ab pre-existing"])
    assert set(ruled_pre_existing(tmp_path, RUN, ["pkg/test_x.py::test_a", "pkg/test_x.py::test_ab"])) == {
        "pkg/test_x.py::test_a",
        "pkg/test_x.py::test_ab",
    }


def test_ruling_survives_resume_for_notes_and_structured(tmp_path: Path) -> None:
    _notes(tmp_path, PREV, [f"{T} pre-existing"])
    (_dir(tmp_path, PREV) / PRE_EXISTING_FILE).write_text(json.dumps({"nodeid": "s.py::t", "reason": "r"}) + "\n", encoding="utf-8")
    rl._write_run(_dir(tmp_path, RUN), {rl.RESUMED_FROM_FIELD: PREV})
    got = ruled_pre_existing(tmp_path, RUN, [T, "s.py::t"])
    assert set(got) == {T, "s.py::t"} and got["s.py::t"] == "r"


def test_resume_cycle_terminates(tmp_path: Path) -> None:
    rl._write_run(_dir(tmp_path, RUN), {rl.RESUMED_FROM_FIELD: PREV})
    rl._write_run(_dir(tmp_path, PREV), {rl.RESUMED_FROM_FIELD: RUN})
    assert ruled_pre_existing(tmp_path, RUN, [T]) == {}


SIZING = "state/sizings/2026-11/2026-11-16-some-work-aa0c96.yaml"
OTHER_SIZING = "state/sizings/2026-11/2026-11-16-other-work-bb1d07.yaml"


def _ruled(repo, run, nodeid, reason) -> None:
    (_dir(repo, run) / PRE_EXISTING_FILE).write_text(json.dumps({"nodeid": nodeid, "reason": reason}) + "\n", encoding="utf-8")


def test_ruling_follows_same_sizing_refire_without_resumed_from(tmp_path: Path) -> None:
    first, refire = "ask-20261116T061241-aa0c96", "warp-2026-11-16-some-work-aa0c96-20261116T070223-911962"
    rl._write_run(_dir(tmp_path, first), {"sizing_rel": SIZING})
    rl._write_run(_dir(tmp_path, refire), {"sizing_rel": SIZING})
    _ruled(tmp_path, first, T, "red at base")
    assert ruled_pre_existing(tmp_path, refire, [T]) == {T: "red at base"}
    _ruled(tmp_path, refire, T, "own reason")
    assert ruled_pre_existing(tmp_path, refire, [T]) == {T: "own reason"}


def test_other_sizings_ruling_never_read(tmp_path: Path) -> None:
    other, refire = "ask-20261116T061241-bb1d07", "warp-2026-11-16-some-work-aa0c96-20261116T070223-911962"
    rl._write_run(_dir(tmp_path, other), {"sizing_rel": OTHER_SIZING})
    rl._write_run(_dir(tmp_path, refire), {"sizing_rel": SIZING})
    _ruled(tmp_path, other, T, "not mine")
    assert ruled_pre_existing(tmp_path, refire, [T]) == {}


def test_unsafe_run_key_refused(tmp_path: Path) -> None:
    with pytest.raises(rl.LedgerRefused):
        ruled_pre_existing(tmp_path, "../x", [T])


@pytest.mark.parametrize("note", [
    f"{T} is NOT pre-existing",
    f"{T} is not a pre-existing failure",
    f"{T} is never pre_existing",
    f"{T} isn't pre-existing",
    f"{T} is non-pre-existing",
])
def test_negated_note_does_not_rule(tmp_path: Path, note) -> None:
    _notes(tmp_path, RUN, [note])
    assert ruled_pre_existing(tmp_path, RUN, [T]) == {}


def test_a_note_naming_a_vitest_test_as_the_runner_prints_it_still_rules_it(tmp_path: Path) -> None:
    _notes(tmp_path, RUN, ["src/a.test.ts > math > adds is pre-existing"])
    assert list(ruled_pre_existing(tmp_path, RUN, ["src/a.test.ts::math > adds"])) == ["src/a.test.ts::math > adds"]
    assert ruled_pre_existing(tmp_path, RUN, ["src/a.test.ts::math", "web/src/b.test.ts::math > adds"]) == {}


def test_a_ruling_on_a_longer_title_does_not_rule_the_test_whose_title_begins_it(tmp_path: Path) -> None:
    _notes(tmp_path, RUN, ["src/a.test.ts > adds numbers is pre-existing"])
    ids = ["src/a.test.ts::adds", "src/a.test.ts::adds numbers"]
    assert list(ruled_pre_existing(tmp_path, RUN, ids)) == ids[1:]
    assert ruled_pre_existing(tmp_path, RUN, ids[:1]) == {}
    _notes(tmp_path, RUN, ["pre-existing: src/a.test.ts::adds numbers, src/a.test.ts::subtracts"])
    assert ruled_pre_existing(tmp_path, RUN, ids[:1]) == {}
    assert list(ruled_pre_existing(tmp_path, RUN, ids[1:])) == ids[1:]


@pytest.mark.parametrize("sep", ["::", " > "])
@pytest.mark.parametrize("title, longer", [
    ("config", "config is valid"),
    ("saves", "saves and reloads"),
    ("total", "total (rounded)"),
    ("total", "total - rounded"),
    ("total", "total as text"),
    ("config", "config is red-black"),
    ("config", "config is red when broken"),
    ("parses 1", "parses 1.5"),
])
@pytest.mark.parametrize("note", ["{}, pre-existing", "{} is pre-existing", "pre-existing: `{}`", "pre-existing: {}"])
def test_a_ruling_on_a_longer_title_leaves_the_shorter_one_red(tmp_path: Path, sep, title, longer, note) -> None:
    _notes(tmp_path, RUN, [note.format(f"src/a.test.ts{sep}{longer}")])
    ids = [f"src/a.test.ts::{title}", f"src/a.test.ts::{longer}"]
    assert list(ruled_pre_existing(tmp_path, RUN, ids)) == ids[1:]


@pytest.mark.parametrize("note", [
    "src/a.test.ts > adds is pre-existing", "src/a.test.ts::adds was red, pre-existing", "src/a.test.ts::adds is pre-existing on main", "pre-existing: `src/a.test.ts::adds`",
    "pre-existing (src/a.test.ts > adds)", "src/a.test.ts::adds: pre-existing", "src/a.test.ts::adds\npre-existing",
])
def test_a_ruling_that_ends_the_title_plainly_counts(tmp_path: Path, note) -> None:
    _notes(tmp_path, RUN, [note])
    assert list(ruled_pre_existing(tmp_path, RUN, ["src/a.test.ts::adds"])) == ["src/a.test.ts::adds"]
