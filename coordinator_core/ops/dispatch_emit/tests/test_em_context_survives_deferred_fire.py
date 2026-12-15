"""A fire:false mint with `em_context`, fired deferred or guard-forced, composes a brief carrying the EM-context block.

Drives `submit_engine_ask.evaluate` for the mint, then `dispatch.emit` / `dispatch.minted_run` on it as the relay and the
hand-edit guard's demand would. The replays are `xfail(strict=True)` and name the drop site measured at 31568d4bda: a hop
that keeps `em_context_digest` and loses `ask_brief`/`ask_brief_file` ends at `SizingFireRefused ... did not arrive`
(a reaped spill file alone ends earlier, in `load_em_brief`, with `--brief-file ...: no such file`).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops import sizing_intake_contract as contract
from coordinator_core.ops.dispatch_emit import em_context_record as rec
from coordinator_core.ops.dispatch_emit import minted_run
from coordinator_core.hooks.submit_engine_ask import _default_emit
from coordinator_core.ops.dispatch_emit.sizing_fire import SizingFireRefused
from coordinator_core.ops.dispatch_emit.tests.test_deferred_em_context_arrival import (  # noqa: F401 -- fixtures
    SENTINEL,
    SID,
    _deferred_params,
    _emit_script,
    repo,
    with_staged_prompts,
)

pytestmark = pytest.mark.complete

ARGS = {"ask": "build it", "source": "relayed", "em_context": SENTINEL}
DIGEST = contract.em_context_digest(SENTINEL)
DROP_SITE = (
    "drop site no-brief-carried: a hop keeps em_context_digest but re-derives params without "
    "ask_brief/ask_brief_file, so op._require_em_context_arrival finds no EM-context block"
)
UNFIXED = "C3: emit recomposes from the record and names the drop site; C2 records the body at submit"


def _without_carrier(params: dict) -> dict:
    return {k: v for k, v in params.items() if k not in ("ask_brief", "ask_brief_file")}


def _truncated(params: dict) -> dict:
    """The brief with its EM-context block cut off, the digest kept."""
    return {**params, "ask_brief": params["ask_brief"].split(contract.EM_CONTEXT_MARKER, 1)[0] or "head only"}


def _inline_params(root: Path, args: dict, monkeypatch) -> dict:
    """The deferred mint's params with the spilled brief read back inline, as the emit sees an inline `ask_brief`."""
    params = _deferred_params(root, args, monkeypatch)
    spill = params.pop("ask_brief_file")
    return {**params, "ask_brief": (root / spill).read_text(encoding="utf-8")}


def _mint(root: Path, params: dict) -> str:
    result = _default_emit({**params, "target_root": root.as_posix(), "session_id": SID, "launcher_child": True}, root)
    assert result.get("ok", True) is not False, result
    return result["run_id"]


def _run_dirs(root: Path) -> set:
    return {p.name for p in (root / "state" / "warp").iterdir()}


def test_record_writes_the_body_under_state_em_context_and_is_idempotent(tmp_path):
    digest = rec.record(tmp_path, f"  {SENTINEL}\n")
    assert digest == DIGEST
    path = tmp_path / "state" / "em-context" / f"{DIGEST}.md"
    assert path.read_text(encoding="utf-8") == SENTINEL
    assert rec.record(tmp_path, SENTINEL) == DIGEST
    assert path.read_text(encoding="utf-8") == SENTINEL


def test_record_strips_a_leading_marker_so_the_digest_names_the_body(tmp_path):
    assert rec.record(tmp_path, f"{contract.EM_CONTEXT_MARKER}\n{SENTINEL}") == DIGEST
    assert rec.recorded(tmp_path, DIGEST) == SENTINEL


def test_recorded_is_none_for_an_unknown_or_unsafe_digest(tmp_path):
    assert rec.recorded(tmp_path, DIGEST) is None
    (tmp_path / "state" / "secret.md").parent.mkdir(parents=True)
    (tmp_path / "state" / "secret.md").write_text("x", encoding="utf-8")
    assert rec.recorded(tmp_path, "../secret") is None
    assert rec.recorded(tmp_path, "") is None


def test_recompose_action_name():
    assert rec.RECOMPOSE_ACTION == "recompose"


@pytest.mark.parametrize("params, em_text, site", [
    ({"ask_brief": "no block here"}, None, "inline-brief-missing-block"),
    ({"ask_brief_file": "scratch/gone.md"}, None, "brief-file-missing:scratch/gone.md"),
    ({"ask_brief_file": "scratch/there.md"}, None, "brief-file-missing-block:scratch/there.md"),
    ({}, "head of a truncated brief", "em-brief-truncated"),
    ({}, None, "no-brief-carried"),
])
def test_drop_site_names_the_carrier_that_lost_the_block(tmp_path, params, em_text, site):
    (tmp_path / "scratch").mkdir()
    (tmp_path / "scratch" / "there.md").write_text("no block here", encoding="utf-8")
    rec.record(tmp_path, SENTINEL)
    assert rec.drop_site({**params, "em_context_digest": DIGEST}, em_text, tmp_path) == site


def test_drop_site_adds_record_missing_when_nothing_is_recorded(tmp_path):
    assert rec.drop_site({"em_context_digest": DIGEST}, None, tmp_path) == "no-brief-carried+record-missing"


def test_a_complete_brief_emits_and_carries_the_block(repo, monkeypatch):
    assert SENTINEL in _emit_script(repo, _inline_params(repo, ARGS, monkeypatch))


def test_deferred_fire_without_the_brief_carrier_still_carries_the_block(repo, monkeypatch):
    params = _deferred_params(repo, ARGS, monkeypatch)
    assert params[contract.EM_CONTEXT_DIGEST_PARAM] == DIGEST and "ask_brief_file" in params
    assert SENTINEL in _emit_script(repo, _without_carrier(params))


def _with_deleted_spill(root: Path, monkeypatch) -> dict:
    params = _deferred_params(root, ARGS, monkeypatch)
    (root / params["ask_brief_file"]).unlink()
    return params


def test_a_deleted_named_spill_recovers_the_block_from_the_record(repo, monkeypatch):
    params = _with_deleted_spill(repo, monkeypatch)
    rec.record(repo, SENTINEL)
    assert rec.recorded(repo, DIGEST) == SENTINEL
    assert SENTINEL in _emit_script(repo, params)


def test_a_deleted_named_spill_without_a_record_refuses_naming_the_drop_site(repo, monkeypatch):
    params = _with_deleted_spill(repo, monkeypatch)
    (repo / rec.RECORD_DIR / f"{DIGEST}.md").unlink(missing_ok=True)
    assert rec.recorded(repo, DIGEST) is None
    with pytest.raises(SizingFireRefused) as exc:
        _emit_script(repo, params)
    text = str(exc.value)
    assert f"brief-file-missing:{params['ask_brief_file']}+record-missing" in text
    assert f'"action":"{rec.RECOMPOSE_ACTION}"' in text
    assert "no such file" not in text


def test_a_deleted_named_spill_without_a_digest_still_refuses_as_no_such_file(repo, monkeypatch):
    params = _with_deleted_spill(repo, monkeypatch)
    params.pop(contract.EM_CONTEXT_DIGEST_PARAM)
    with pytest.raises(SizingFireRefused) as exc:
        _emit_script(repo, params)
    assert "no such file" in str(exc.value)


def test_a_named_spill_outside_the_repo_cannot_use_record_recovery(repo, monkeypatch):
    params = _with_deleted_spill(repo, monkeypatch)
    params["ask_brief_file"] = "../missing.md"
    assert rec.recorded(repo, DIGEST) == SENTINEL
    with pytest.raises(SizingFireRefused, match="outside the repo root"):
        _emit_script(repo, params)


def test_guard_forced_fire_of_a_minted_run_without_the_brief_carrier_still_carries_the_block(repo, monkeypatch):
    params = _inline_params(repo, ARGS, monkeypatch)
    run_id = _mint(repo, params)
    assert minted_run._handler({"run_id": run_id, "action": "start"}, repo)["ok"] is True
    assert SENTINEL in _emit_script(repo, _without_carrier(params))


def test_a_truncated_brief_still_carries_the_block(repo, monkeypatch):
    assert SENTINEL in _emit_script(repo, _truncated(_inline_params(repo, ARGS, monkeypatch)))


def test_an_unrecoverable_digest_refusal_names_the_drop_site_and_the_recompose_recovery(repo):
    params = {"ask": "build it", "ask_source": "relayed", contract.EM_CONTEXT_DIGEST_PARAM: DIGEST}
    with pytest.raises(SizingFireRefused) as exc:
        _emit_script(repo, params)
    text = str(exc.value)
    assert "no-brief-carried" in text
    assert "dispatch.minted_run" in text and f'"action":"{rec.RECOMPOSE_ACTION}"' in text
    assert "Resubmit with em_context" not in text


def test_recompose_rebuilds_the_existing_run_with_the_recorded_body_and_no_new_run(repo, monkeypatch):
    params = _inline_params(repo, ARGS, monkeypatch)
    run_id = _mint(repo, params)
    rec.record(repo, SENTINEL)
    script_rel = f"scratch/warp/{run_id}.workflow.mjs"
    (repo / script_rel).write_text("// brief lost\n", encoding="utf-8")
    before = _run_dirs(repo)
    out = minted_run._handler({"run_id": run_id, "action": rec.RECOMPOSE_ACTION}, repo)
    assert out["ok"] is True and out["run_id"] == run_id, out
    assert _run_dirs(repo) == before
    assert SENTINEL in with_staged_prompts(repo, (repo / script_rel).read_text(encoding="utf-8"))


def test_recorded_refuses_a_file_whose_content_does_not_hash_to_its_name_and_record_repairs_it(tmp_path):
    path = tmp_path / rec.RECORD_DIR / f"{DIGEST}.md"
    path.parent.mkdir(parents=True)
    path.write_text("torn", encoding="utf-8")
    assert rec.recorded(tmp_path, DIGEST) is None
    assert rec.record(tmp_path, SENTINEL) == DIGEST
    assert rec.recorded(tmp_path, DIGEST) == SENTINEL


def test_record_round_trips_a_crlf_body_over_its_original_bytes(tmp_path):
    body = "line one\r\nline two"
    digest = rec.record(tmp_path, body)
    assert digest == contract.em_context_digest(body)
    assert (tmp_path / rec.RECORD_DIR / f"{digest}.md").read_bytes() == body.encode("utf-8")
    assert rec.recorded(tmp_path, digest) == body


def test_a_crlf_spilled_brief_matches_its_digest_over_the_original_bytes(tmp_path):
    from coordinator_core.ops.dispatch_emit.op import _require_em_context_arrival

    body = "line one\r\nline two"
    digest = contract.em_context_digest(body)
    (tmp_path / "scratch").mkdir()
    (tmp_path / "scratch" / "brief.md").write_bytes(f"head\r\n\r\n{contract.EM_CONTEXT_MARKER}\n{body}".encode("utf-8"))
    params = {"ask_brief_file": "scratch/brief.md", contract.EM_CONTEXT_DIGEST_PARAM: digest}
    sentinel_brief = object()
    assert _require_em_context_arrival(params, sentinel_brief, tmp_path) is sentinel_brief


def test_a_crlf_body_that_changed_still_refuses_without_a_record(tmp_path):
    from coordinator_core.ops.dispatch_emit.op import _require_em_context_arrival

    digest = contract.em_context_digest("line one\r\nline two")
    (tmp_path / "scratch").mkdir()
    (tmp_path / "scratch" / "brief.md").write_bytes(
        f"head\n\n{contract.EM_CONTEXT_MARKER}\nline one\nline two".encode()
    )
    params = {"ask_brief_file": "scratch/brief.md", contract.EM_CONTEXT_DIGEST_PARAM: digest}
    with pytest.raises(SizingFireRefused):
        _require_em_context_arrival(params, None, tmp_path)


def test_a_failed_recompose_restores_the_prior_run_token(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import op, run_token

    params = _inline_params(repo, ARGS, monkeypatch)
    run_id = _mint(repo, params)
    rec.record(repo, SENTINEL)
    held = run_token._read_rec(repo, run_id)
    held_token = run_token.escrowed(repo, run_id)
    assert held is not None and held_token

    def refuse(*_a, **_k):
        raise RuntimeError("emit broke")

    monkeypatch.setattr(op, "_dispatch_emit", refuse)
    out = minted_run._handler({"run_id": run_id, "action": rec.RECOMPOSE_ACTION}, repo)
    assert out["ok"] is False and minted_run.REFUSAL_RECOMPOSE_FAILED in str(out), out
    assert run_token._read_rec(repo, run_id) == held
    assert run_token.escrowed(repo, run_id) == held_token
