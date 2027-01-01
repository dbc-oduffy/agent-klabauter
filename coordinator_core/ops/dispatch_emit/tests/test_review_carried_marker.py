"""Pins CommitRequest.review_carried (marker round-trip, landing_remedy.review_carried_withholds) and the record of files
left out of review: preps of different slices never lift each other's holds."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from coordinator_core.ops.dispatch_emit import landing_remedy as lr
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.commit_request import (
    MARKER_PREFIX,
    ChunkCommit,
    CommitRequest,
    parse_marker,
    render_marker,
)

_CHUNKS = (ChunkCommit(id="C1", title="t", paths=("a.py",), prefixes=(), report="r.md"),)


def _req(**kw) -> CommitRequest:
    return CommitRequest(chunks=_CHUNKS, deliverable_id=None, session_id=None, repo_root=None,
                         plan_path="p.md", **kw)


def _payload(line: str) -> dict:
    return json.loads(line[len(MARKER_PREFIX):])


def test_review_carried_round_trips_sorted_and_forward_slash():
    req = _req(review_only=True, review_carried=("z/b.py", "a\\c.py"))
    line = render_marker(req)
    assert _payload(line)["review_carried"] == ["a/c.py", "z/b.py"]
    assert parse_marker(line).review_carried == ("a/c.py", "z/b.py")


def test_plain_and_non_review_only_markers_never_carry_the_key():
    assert "review_carried" not in _payload(render_marker(_req()))
    assert "review_carried" not in _payload(render_marker(_req(review_only=True)))
    assert "review_carried" not in _payload(render_marker(_req(review_carried=("a.py",))))


def test_older_marker_parses_to_empty_and_non_strings_drop():
    assert parse_marker(render_marker(_req(review_only=True))).review_carried == ()
    payload = _payload(render_marker(_req(review_only=True)))
    payload["review_carried"] = ["a.py", 3, None]
    line = MARKER_PREFIX + json.dumps(payload)
    assert parse_marker(line).review_carried == ("a.py",)


def test_withholds_names_carried_paths_for_review_only_only():
    assert lr.review_carried_withholds(_req(review_only=True, review_carried=("a.py",))) == {
        "a.py": lr.REVIEW_CARRIED_REASON
    }
    assert lr.review_carried_withholds(_req(review_carried=("a.py",))) == {}
    assert lr.review_carried_withholds(_req(review_only=True)) == {}


RUN = "ask-20261224T100000-abc123"
WHY = ("attribution was refused", ["ask-peer"])


def _held(root, inline_review=None):
    return sorted(lr.review_left_out_withholds(root, [RUN], inline_review or {}))


def test_a_clean_prep_of_another_slice_keeps_the_hold(tmp_path):
    lr.record_review_left_out(tmp_path, RUN, ["a.py", "b.py"], {"a.py": WHY})
    lr.record_review_left_out(tmp_path, RUN, ["c.py"], {})
    lr.record_review_left_out(tmp_path, RUN, ["c.py", "d.py"], {"d.py": WHY})

    assert _held(tmp_path) == ["a.py", "d.py"]


def test_a_prep_that_reviews_the_file_lifts_its_own_hold_only(tmp_path):
    lr.record_review_left_out(tmp_path, RUN, ["a.py"], {"a.py": WHY})
    lr.record_review_left_out(tmp_path, RUN, ["d.py"], {"d.py": WHY})
    lr.record_review_left_out(tmp_path, RUN, ["a.py", "c.py"], {})

    assert _held(tmp_path) == ["d.py"]


def test_preps_at_the_same_time_lose_no_hold(tmp_path):
    names = [f"m{i}.py" for i in range(24)]
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda n: lr.record_review_left_out(tmp_path, RUN, [n], {n: WHY}), names))

    assert _held(tmp_path) == sorted(names)


def test_a_run_that_left_nothing_out_gets_no_record(tmp_path):
    lr.record_review_left_out(tmp_path, RUN, ["a.py"], {})

    assert not record_dir(tmp_path, RUN).exists() and _held(tmp_path) == []


@pytest.mark.parametrize("line", ["{", json.dumps({"left_out": {}}), json.dumps({"left_out": {"a.py": {}}, "reviewed": []})])
def test_a_line_that_cannot_be_read_refuses(tmp_path, line):
    lr.record_review_left_out(tmp_path, RUN, ["a.py"], {"a.py": WHY})
    with (record_dir(tmp_path, RUN) / lr.REVIEW_LEFT_OUT_FILE).open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")

    with pytest.raises(ValueError, match="unreadable"):
        _held(tmp_path)


def test_a_line_that_did_not_reach_the_disk_is_an_error(tmp_path, monkeypatch):
    monkeypatch.setattr("coordinator_core.atomic_append.append_line", lambda *a, **k: False)

    with pytest.raises(OSError):
        lr.record_review_left_out(tmp_path, RUN, ["a.py"], {"a.py": WHY})
