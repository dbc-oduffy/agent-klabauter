"""A refire of a halted warp run whose id already ends -YYYYMMDDTHHMMSS-xxxxxx keeps one stamp, and the
emit reply's run_id is the id the emitted script carries."""

from __future__ import annotations

import re

import pytest

from coordinator_core.ops.dispatch_emit import op
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.halted_run import write_halt_marker
from coordinator_core.ops.dispatch_emit.tests.test_refire_resumes_halted_run import (  # noqa: F401
    REL as FIXTURE_REL,
    _emit_by,
    repo,
)

pytestmark = pytest.mark.complete

STEM = "2026-11-14-extract-roi-decode-memory-da0987"
STAMP = "20261114T111656-1c9aeb"
HALTED = f"warp-{STEM}-{STAMP}"
SIZING = f"state/sizings/{STEM}.yaml"
ONE_STAMP = re.compile(rf"^warp-{STEM}-\d{{8}}T\d{{6}}-[0-9a-f]{{6}}$")


def _halt(repo, sizing=SIZING):
    (repo / sizing).write_text((repo / FIXTURE_REL).read_text(encoding="utf-8"), encoding="utf-8")
    rl.start(repo, HALTED)
    rl.bind(repo, HALTED, sizing, ask_text="the ask")
    write_halt_marker(record_dir(repo, HALTED), halted="criterion", sizing_rel=sizing)


def _fire(repo, sizing=SIZING, **extra):
    return op._dispatch_emit({"ask": True, "sizing_path": sizing, **extra}, repo_root=repo)


def _script_run_ids(reply):
    text = open(reply["path"], encoding="utf-8").read()
    return set(re.findall(r"warp-[0-9a-z-]*?\d{8}T\d{6}-[0-9a-f]{6}(?:-\d{8}T\d{6}-[0-9a-f]{6})*", text))


def test_a_rebound_refire_reuses_the_stamped_id_verbatim_and_the_script_carries_it(repo):
    _halt(repo)
    reply = _fire(repo)
    assert reply["run_id"] == HALTED
    assert _script_run_ids(reply) == {HALTED}


def test_a_refire_whose_halted_id_is_not_rebindable_mints_one_stamp_and_the_script_agrees(repo, monkeypatch):
    _halt(repo)
    _emit_by(repo, "dead-peer", False, monkeypatch, run_id=HALTED)
    reply = _fire(repo)
    assert reply["run_id"] != HALTED
    assert ONE_STAMP.fullmatch(reply["run_id"]), reply["run_id"]
    assert _script_run_ids(reply) == {reply["run_id"]}


@pytest.mark.parametrize("carried", [f"{STEM}-{STAMP}", f"warp-{STEM}-{STAMP}", f"{STEM}-{STAMP}-{STAMP}"])
def test_a_sizing_named_by_a_stamped_or_doubly_stamped_id_mints_exactly_one_stamp(repo, carried):
    named = f"state/sizings/{carried}.yaml"
    (repo / named).write_text((repo / FIXTURE_REL).read_text(encoding="utf-8"), encoding="utf-8")
    reply = _fire(repo, named)
    assert ONE_STAMP.fullmatch(reply["run_id"]), reply["run_id"]
    assert reply["run_id"] in _script_run_ids(reply)
    assert op._unstamped_stem(named) == STEM


@pytest.mark.parametrize("key", ["preminted_run_id", "reserved_run_id"])
def test_a_doubly_stamped_premint_or_reservation_is_refused_never_adopted(repo, key):
    _halt(repo)
    with pytest.raises(ValueError):
        _fire(repo, **{key: f"{HALTED}-{STAMP}"})


@pytest.mark.parametrize("dead", [False, True])
def test_a_launcher_child_refire_replies_one_stamp_or_the_halted_id(repo, monkeypatch, dead):
    _halt(repo)
    if dead:
        _emit_by(repo, "dead-peer", False, monkeypatch, run_id=HALTED)
    reply = _fire(repo, launcher_child=True, launcher_id=f"resume-{HALTED}-b303e6", reserved_run_id=HALTED)
    assert ONE_STAMP.fullmatch(reply["run_id"]), reply["run_id"]
    assert (reply["run_id"] == HALTED) is (not dead)
    assert _script_run_ids(reply) == {reply["run_id"]}


ASK_RUN = "ask-20261114T101010-da0987"


@pytest.mark.parametrize("dead", [False, True])
@pytest.mark.parametrize("with_ask_run", [False, True])
def test_a_launcher_child_resume_of_a_nested_dated_sizing_never_doubles_the_stamp(repo, monkeypatch, dead, with_ask_run):
    sizing = f"state/sizings/2026-11/{STEM}.yaml"
    (repo / "state/sizings/2026-11").mkdir()
    _halt(repo, sizing)
    if with_ask_run:
        rl.start(repo, ASK_RUN)
        rl.bind(repo, ASK_RUN, sizing, ask_text="the ask")
        write_halt_marker(record_dir(repo, ASK_RUN), halted="criterion", sizing_rel=sizing)
    if dead:
        _emit_by(repo, "dead-peer", False, monkeypatch, run_id=HALTED)
    reply = _fire(repo, sizing, launcher_child=True, launcher_id=f"resume-{HALTED}-13b315")
    assert ONE_STAMP.fullmatch(reply["run_id"]) or reply["run_id"] == ASK_RUN, reply["run_id"]
    assert _script_run_ids(reply) <= {reply["run_id"], HALTED, ASK_RUN}


@pytest.mark.parametrize("second", [{}, {"launcher_child": True, "launcher_id": f"resume-{HALTED}-13b315"}])
def test_a_second_emit_after_a_rebound_refire_replies_one_stamp(repo, second):
    _halt(repo)
    first = _fire(repo, launcher_child=True, launcher_id=f"resume-{HALTED}-b303e6")
    assert first["run_id"] == HALTED
    again = _fire(repo, **second)
    assert ONE_STAMP.fullmatch(again["run_id"]), again
    assert _script_run_ids(again) == {again["run_id"]}


def _launcher_result(tmp_path, relayed_run_id, path_stem):
    from coordinator_core.ops.dispatch_emit.tests import test_fan_launcher as fan_t

    _, script = fan_t._write(tmp_path, ids=(HALTED, "ask-r2"))
    result, _calls, _labels = fan_t._run_child_stage(script, "ab" * 32, emit_run_id=relayed_run_id, emit_stem=path_stem)
    return result


def test_a_relayed_run_id_with_its_stamp_repeated_does_not_refuse_the_child_whose_script_path_it_is(tmp_path):
    result = _launcher_result(tmp_path, f"{HALTED}-{STAMP}", HALTED)
    assert result["status"] != "emit_refused", result


def test_a_relayed_run_id_naming_a_different_run_than_the_script_path_is_still_refused(tmp_path):
    other = f"warp-{STEM}-20261114T999999-ffffff"
    result = _launcher_result(tmp_path, other, other)
    assert result["status"] == "emit_refused"
    assert f"emit reply run_id {other} is not {HALTED}" in result["error"]


def test_a_halt_resume_hint_naming_the_stamped_id_reuses_it(repo):
    _halt(repo)
    reply = _fire(repo, reserved_run_id=HALTED)
    assert reply["run_id"] == HALTED
    assert _script_run_ids(reply) == {HALTED}
