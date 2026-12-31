"""A stored delivery_not_run value is a stated reason, never a staged-prompt pointer."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, land_run, terminal_commit_review
from coordinator_core.ops.dispatch_emit.tests.test_ask_staged_prompts import _compose
from coordinator_core.ops.review_mint.roster import DELIVERY_NOT_ROSTERED, delivery_not_run_reason
from coordinator_core.ops.workflow_scaffold import _js_string_literal

_POINTER = "Read {}p-2e5702be.md in full and follow it as the rest of this brief.\n"
_WRITERS = [land_run._stage_returns, terminal_commit_review._stage_returns]
_TIER = "tier XL excludes coordinator:delivery-verifier"


@pytest.mark.usefixtures("readable_compose")
def test_the_composed_ask_script_states_the_roster_reason() -> None:
    sink: dict[str, str] = {}
    script = _compose(staged_out=sink)
    assert f"_deliveryNotRun = {_js_string_literal(DELIVERY_NOT_ROSTERED)}" in script
    assert DELIVERY_NOT_ROSTERED not in sink.values()


@pytest.mark.parametrize("reason", [
    DELIVERY_NOT_ROSTERED, _TIER, "size unknown excludes coordinator:delivery-verifier",
])
def test_no_compile_time_reason_is_staged(reason: str) -> None:
    js = f"const r = {_js_string_literal(reason)};\n"
    assert ask_compose._stage_residual_runs(js, lambda n, t: "STAGED") == js


def test_ordinary_prose_that_mentions_an_exclusion_is_still_staged() -> None:
    js = f"const r = {_js_string_literal(_TIER + ', so report the gap to the lead.')};\n"
    assert "STAGED" in ask_compose._stage_residual_runs(js, lambda n, t: "STAGED")


@pytest.mark.parametrize("prefix", [
    "/repo/state/warp/r/prompts/", "state/warp/r/prompts/",
    "C:\\repo\\state\\warp\\r\\prompts\\", "C:/repo/state/warp/r/prompts/",
])
def test_a_pointer_whose_file_is_gone_reads_as_an_exclusion(prefix: str, tmp_path) -> None:
    assert delivery_not_run_reason(_POINTER.format(prefix), tmp_path) == DELIVERY_NOT_ROSTERED


@pytest.mark.parametrize("value", [
    "rejected: " + _POINTER.format("/r/prompts/"), "returned no result", _TIER, None,
])
def test_anything_that_is_not_a_whole_pointer_is_unchanged(value, tmp_path) -> None:
    assert delivery_not_run_reason(value, tmp_path) == value


@pytest.mark.parametrize("writer", _WRITERS)
@pytest.mark.parametrize("absolute", [False, True])
def test_both_writers_store_the_text_of_a_readable_prompt_file(writer, absolute: bool, tmp_path) -> None:
    (tmp_path / "rec" / "prompts").mkdir(parents=True)
    (tmp_path / "rec" / "prompts" / "p-2e5702be.md").write_text(_TIER, encoding="utf-8")
    pointer = _POINTER.format(f"{tmp_path.as_posix()}/rec/prompts/" if absolute else "rec/prompts/")
    out = writer({"prep": {}, "delivery_not_run": pointer}, tmp_path)
    assert out["delivery_not_run"] == _TIER


@pytest.mark.parametrize("writer", _WRITERS)
def test_both_writers_keep_a_failure_reason(writer, tmp_path) -> None:
    reason = "rejected: could not read /r/prompts/p-2e5702be.md"
    assert writer({"prep": {}, "delivery_not_run": reason}, tmp_path)["delivery_not_run"] == reason


@pytest.mark.parametrize("check", [land_run._delivery_not_rostered, terminal_commit_review._delivery_not_rostered])
def test_the_not_rostered_checks_read_through_a_pointer(check, tmp_path) -> None:
    assert check({"delivery_not_run": _POINTER.format("/gone/prompts/")}, tmp_path)
    assert not check({"delivery_not_run": "returned no result"}, tmp_path)
