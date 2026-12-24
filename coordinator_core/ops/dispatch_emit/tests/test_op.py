"""
Tests for coordinator_core.ops.dispatch_emit.op ("dispatch.emit").

Spec backlink: pln-the-emitter-turns-a-plan-spine-d08dda § C5.
"""

from __future__ import annotations

import json
import re
import textwrap
from pathlib import Path

import pytest


from coordinator_core.authz.classification import OP_CLASSIFICATION, OpClass
from coordinator_core.ipc import _REGISTRY
from coordinator_core.ops.dispatch_emit.emit import NoWavesError
from coordinator_core.ops.dispatch_emit.op import (
    ForeignEmissionError,
    PathEscapeError,
    _dispatch_emit,
)
from coordinator_core.ops.dispatch_emit.pathspec import NoWritesDeclaredError
from coordinator_core.ops.dispatch_emit.pipeline_contract import PipelineEmitRefused
from coordinator_core.ops.dispatch_emit.tests.test_ask_ledger_seed import repo as ask_repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_cli_research_route import _write_sizing, repo  # noqa: F401

pytestmark = pytest.mark.complete

_FIXTURE_PLAN = textwrap.dedent(
    """\
    ---
    title: "Fixture plan"
    created: 2026-08-13
    author: test
    status: draft
    branch: "work/fixture"
    plan_id: "pln-fixture"
    deliverable_id: "dlv-fixture"
    initiative: null
    sizing_object: "state/sizings/fixture.yaml"
    scope_mode: feature
    problem_set: inline
    ---

    # Fixture plan

    ## Tasks

    ```yaml plan-tasks
    - id: F1
      title: First fixture chunk
      change_kind: code-edit
      surface: coordinator_core/ops/dispatch_emit/spine_read.py
      writes:
        - coordinator_core/ops/dispatch_emit/spine_read.py
      reads: []
      queue_scope: project
      disposition: open
      body: |
        Fixture body.
    - id: F2
      title: Second fixture chunk
      change_kind: code-edit
      surface: coordinator_core/ops/dispatch_emit/wave_map.py
      writes:
        - coordinator_core/ops/dispatch_emit/wave_map.py
      reads: []
      queue_scope: project
      disposition: open
      body: |
        Fixture body.
    ```
    """
)


def _write_fixture_plan(tmp_path):
    plan_path = tmp_path / "fixture-plan.md"
    plan_path.write_text(_FIXTURE_PLAN, encoding="utf-8")
    return plan_path


# ---------------------------------------------------------------------------
# Registry resolution
# ---------------------------------------------------------------------------


def test_inventory_location_allows_one_month_folder_and_no_other_nesting(tmp_path):
    from coordinator_core.ops.dispatch_emit.op import InventoryOutsideRepoError, _refuse_inventory_outside_repo

    home = tmp_path / "state" / "mise-inventory"
    for ok in (home / "r.md", home / "2026-11" / "r.md"):
        _refuse_inventory_outside_repo(str(ok), tmp_path)
    for bad in (home / "other" / "r.md", home / "2026-11" / "deep" / "r.md"):
        with pytest.raises(InventoryOutsideRepoError, match="is not under"):
            _refuse_inventory_outside_repo(str(bad), tmp_path)


def test_dispatch_emit_resolves_through_the_op_registry():
    assert "dispatch.emit" in _REGISTRY
    assert _REGISTRY["dispatch.emit"] is _dispatch_emit


def test_dispatch_emit_is_classified_mutating():
    assert "dispatch.emit" in OP_CLASSIFICATION
    assert OP_CLASSIFICATION["dispatch.emit"] is OpClass.MUTATING


# ---------------------------------------------------------------------------
# Path guard — required params, and rejecting an out-of-bounds output path
# ---------------------------------------------------------------------------


def test_dispatch_emit_requires_plan_path():
    with pytest.raises(ValueError, match="plan_path"):
        _dispatch_emit({"output_path": "/tmp/whatever.mjs"})


def test_dispatch_emit_requires_output_path(tmp_path):
    plan_path = _write_fixture_plan(tmp_path)
    with pytest.raises(ValueError, match="output_path"):
        _dispatch_emit({"plan_path": str(plan_path)})


def test_dispatch_emit_rejects_an_out_of_bounds_output_path(tmp_path):
    plan_path = _write_fixture_plan(tmp_path)
    contained_dir = tmp_path / "contained"
    contained_dir.mkdir()
    escaping_output = tmp_path / "outside" / "escaped.mjs"

    with pytest.raises(PathEscapeError):
        _dispatch_emit(
            {
                "plan_path": str(plan_path),
                "output_path": str(escaping_output),
                "target_root": str(contained_dir),
            }
        )

    assert not escaping_output.exists()


# ---------------------------------------------------------------------------
# Round trip — emits to a temp path, returns both the path and the verdict
# ---------------------------------------------------------------------------


def test_dispatch_emit_round_trip_writes_and_returns_verdict(tmp_path):
    plan_path = _write_fixture_plan(tmp_path)
    output_path = tmp_path / "out" / "emitted.mjs"
    output_path.parent.mkdir()

    result = _dispatch_emit(
        {
            "plan_path": str(plan_path),
            "output_path": str(output_path),
        }
    )

    assert result["path"] == str(output_path.resolve())
    assert output_path.is_file()
    written = output_path.read_text(encoding="utf-8")
    assert written  # non-empty script was actually written
    assert result["ok"] is True
    assert result["error_count"] == 0
    assert isinstance(result["findings"], list)
    assert isinstance(result["warn_count"], int)


def test_dispatch_emit_degrades_every_coordinator_agent_type_for_a_bare_host_caller(tmp_path, monkeypatch):
    """A host with no env override, no plugin env and no plugin install cannot
    run `coordinator:*` types: the emit refuses naming them and writes nothing."""
    from coordinator_core.ops.dispatch_emit.emit import UnresolvedAgentTypeError

    _bare_host(tmp_path, monkeypatch)
    plan_path = _write_fixture_plan(tmp_path)
    output_path = tmp_path / "out" / "emitted.mjs"
    output_path.parent.mkdir()

    with pytest.raises(UnresolvedAgentTypeError, match=r"host cannot resolve .*coordinator:executor"):
        _dispatch_emit({"plan_path": str(plan_path), "output_path": str(output_path)})
    assert not output_path.exists()


def _bare_host(tmp_path, monkeypatch):
    """No env override, no plugin env, and an empty config dir / content root."""
    from coordinator_core.subagent_sandbox import provision_report

    monkeypatch.delenv("COORDINATOR_AGENT_TYPE_HOST", raising=False)
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    monkeypatch.setattr(provision_report, "read_content_root", lambda: "")


def test_dispatch_emit_installed_plugin_resolves_without_env(tmp_path, monkeypatch):
    """The emitter subprocess has no harness plugin env; an install record
    naming a coordinator plugin with content must keep the host
    non-degraded."""
    _bare_host(tmp_path, monkeypatch)
    install = tmp_path / "installed-coordinator"
    (install / "snippets").mkdir(parents=True)
    plugins = tmp_path / "claude-config" / "plugins"
    plugins.mkdir(parents=True)
    (plugins / "installed_plugins.json").write_text(
        json.dumps({"plugins": {"coordinator@mkt": [{"installPath": str(install)}]}}),
        encoding="utf-8",
    )

    plan_path = _write_fixture_plan(tmp_path)
    output_path = tmp_path / "out" / "emitted.mjs"
    output_path.parent.mkdir()
    result = _dispatch_emit({"plan_path": str(plan_path), "output_path": str(output_path)})

    assert result["ok"] is True
    written = output_path.read_text(encoding="utf-8")
    assert "Agent-type host degradation" not in written
    assert "coordinator:executor" in written


def test_dispatch_emit_defaults_target_root_to_output_path_parent(tmp_path):
    plan_path = _write_fixture_plan(tmp_path)
    output_path = tmp_path / "emitted.mjs"

    result = _dispatch_emit(
        {
            "plan_path": str(plan_path),
            "output_path": str(output_path),
        }
    )

    assert result["path"] == str(output_path.resolve())
    assert output_path.is_file()


def test_dispatch_emit_defaults_target_root_to_repo_root_when_given(tmp_path):
    # (Review: code-reviewer 8479038e, Finding 1) — when the request carries
    # a repo_root, a caller-named output_path OUTSIDE that repo_root escapes
    # even without an explicit target_root: the default now meaningfully
    # constrains, rather than trivially satisfying containment against its
    # own parent.
    plan_path = _write_fixture_plan(tmp_path)
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    outside_output = tmp_path / "elsewhere" / "emitted.mjs"
    outside_output.parent.mkdir()

    with pytest.raises(PathEscapeError):
        _dispatch_emit(
            {
                "plan_path": str(plan_path),
                "output_path": str(outside_output),
            },
            repo_root=repo_root,
        )
    assert not outside_output.exists()


# ---------------------------------------------------------------------------
# Findings and refusals propagate uncaught through the op boundary
# (docstring's "Raises" contract, Finding 2 — code-reviewer 8479038e)
# ---------------------------------------------------------------------------


def test_dispatch_emit_propagates_a_missing_plan_path(tmp_path):
    missing_plan = tmp_path / "does-not-exist.md"
    output_path = tmp_path / "emitted.mjs"

    with pytest.raises(FileNotFoundError):
        _dispatch_emit(
            {
                "plan_path": str(missing_plan),
                "output_path": str(output_path),
            }
        )
    assert not output_path.exists()


def test_dispatch_emit_propagates_an_unwritable_output_path(tmp_path):
    plan_path = _write_fixture_plan(tmp_path)
    # output_path names an existing DIRECTORY, so write_text() raises --
    # the guard/emit steps succeed, only the final write fails, so this
    # exercises the "write itself fails" leg distinct from the escape guard.
    unwritable_output = tmp_path / "a-directory"
    unwritable_output.mkdir()

    # POSIX raises IsADirectoryError for this; Windows raises PermissionError
    # (WinError 5) for the same condition. Both are OSError subclasses and both
    # are the "the write itself failed" leg this test exercises.
    with pytest.raises((IsADirectoryError, PermissionError)):
        _dispatch_emit(
            {
                "plan_path": str(plan_path),
                "output_path": str(unwritable_output),
            }
        )


def test_dispatch_emit_propagates_an_emitter_refusal(tmp_path):
    # A spine with a LOCATED but empty task-spine block derives zero waves,
    # so emit_script -> compose_script raises NoWavesError uncaught -- no
    # false-success shape, no partial write.
    empty_spine_plan = tmp_path / "empty-spine-plan.md"
    empty_spine_plan.write_text(
        textwrap.dedent(
            """\
            ---
            title: "Empty spine plan"
            created: 2026-08-13
            author: test
            status: draft
            branch: "work/fixture"
            plan_id: "pln-empty"
            deliverable_id: "dlv-empty"
            initiative: null
            sizing_object: "state/sizings/empty.yaml"
            scope_mode: feature
            problem_set: inline
            ---

            # Empty spine plan

            ## Tasks

            ```yaml plan-tasks
            []
            ```
            """
        ),
        encoding="utf-8",
    )
    output_path = tmp_path / "emitted.mjs"

    with pytest.raises(NoWavesError):
        _dispatch_emit(
            {
                "plan_path": str(empty_spine_plan),
                "output_path": str(output_path),
            }
        )
    assert not output_path.exists()


def test_dispatch_emit_propagates_a_pathspec_refusal(tmp_path):
    # A row with no `writes:` and a non-concrete (subsystem-shaped) surface
    # contributes no path, so `pathspec.commit_pathspec` refuses with
    # NoWritesDeclaredError -- a DIFFERENT refusal site than NoWavesError
    # (raised downstream, in pathspec.py, not emit.py), same
    # propagates-uncaught contract.
    no_writes_plan = tmp_path / "no-writes-plan.md"
    no_writes_plan.write_text(
        textwrap.dedent(
            """\
            ---
            title: "No writes plan"
            created: 2026-08-13
            author: test
            status: draft
            branch: "work/fixture"
            plan_id: "pln-no-writes"
            deliverable_id: "dlv-no-writes"
            initiative: null
            sizing_object: "state/sizings/no-writes.yaml"
            scope_mode: feature
            problem_set: inline
            ---

            # No writes plan

            ## Tasks

            ```yaml plan-tasks
            - id: F1
              title: No-writes chunk
              change_kind: doc-edit
              surface: dispatch_emit
              reads: []
              queue_scope: project
              disposition: open
              body: |
                Fixture body.
            ```
            """
        ),
        encoding="utf-8",
    )
    output_path = tmp_path / "emitted.mjs"

    with pytest.raises(NoWritesDeclaredError):
        _dispatch_emit(
            {
                "plan_path": str(no_writes_plan),
                "output_path": str(output_path),
            }
        )
    assert not output_path.exists()


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))


# ---------------------------------------------------------------------------
# Foreign-emission refusal
# (state/bug-backlog/2026-08-30-the-emitted-workflow-mjs-is-written-to-a-
#  557dc3eb46ab.yaml -- a peer's emit over the shared plan-relative path
#  became what this session fired.)
# ---------------------------------------------------------------------------


def test_dispatch_emit_re_emitting_identical_bytes_is_silent(tmp_path):
    """The emitter is deterministic over an unchanged plan, so the ordinary
    re-emit must not be mistaken for a peer's."""
    plan_path = _write_fixture_plan(tmp_path)
    output_path = tmp_path / "emitted.mjs"
    params = {"plan_path": str(plan_path), "output_path": str(output_path)}

    first = _dispatch_emit(dict(params))
    second = _dispatch_emit(dict(params))

    assert first["path"] == second["path"]
    assert output_path.is_file()


def test_dispatch_emit_refuses_to_overwrite_a_different_emission(tmp_path):
    plan_path = _write_fixture_plan(tmp_path)
    output_path = tmp_path / "emitted.mjs"
    output_path.write_text(
        "// a peer's emission, generated from a different plan state",
        encoding="utf-8",
        newline="",
    )
    peer_bytes = output_path.read_bytes()

    with pytest.raises(ForeignEmissionError) as excinfo:
        _dispatch_emit(
            {"plan_path": str(plan_path), "output_path": str(output_path)}
        )

    assert "already holds a DIFFERENT emission" in str(excinfo.value)
    # The refusal must not have written anything -- the peer's bytes stand.
    assert output_path.read_bytes() == peer_bytes


def test_foreign_emission_refusal_is_short_whole_and_repo_relative(tmp_path):
    from coordinator_core.ops.dispatch_emit.op import _refuse_foreign_emission

    (tmp_path / ".git").mkdir()
    target = tmp_path / "state" / "warp" / (
        "warp-2026-10-16-foreign-emission-refusal-and-fresh-output-path-20261016T200022-dc28d4.workflow.mjs"
    )
    target.parent.mkdir(parents=True)
    target.write_text("// peer", encoding="utf-8", newline="")
    with pytest.raises(ForeignEmissionError) as excinfo:
        _refuse_foreign_emission(target, "// ours", "me", tmp_path)
    msg = str(excinfo.value)
    assert len(msg) <= 280
    assert msg.startswith("state/warp/") and str(tmp_path.as_posix()) not in msg and "\\" not in msg
    assert msg.endswith("pass force=true deliberately.")


def test_dispatch_emit_force_overwrites_a_different_emission(tmp_path):
    plan_path = _write_fixture_plan(tmp_path)
    output_path = tmp_path / "emitted.mjs"
    output_path.write_text("// a peer's emission", encoding="utf-8", newline="")

    result = _dispatch_emit(
        {
            "plan_path": str(plan_path),
            "output_path": str(output_path),
            "force": True,
        }
    )

    assert result["ok"] is True
    assert "a peer's emission" not in output_path.read_text(encoding="utf-8")


def test_dispatch_emit_overwrites_its_own_earlier_emission_same_session(tmp_path):
    """#90 item 3: a session re-emitting its own earlier output (a changed
    plan, a retry) is not a foreign write -- only the byte diff said so, and
    the receipt's own session_id is the evidence that tells the two apart.
    """
    plan_path = _write_fixture_plan(tmp_path)
    output_path = tmp_path / "emitted.mjs"

    first = _dispatch_emit(
        {
            "plan_path": str(plan_path),
            "output_path": str(output_path),
            "description": "first pass",
            "session_id": "session-same",
        }
    )
    assert first["ok"] is True

    second = _dispatch_emit(
        {
            "plan_path": str(plan_path),
            "output_path": str(output_path),
            "description": "second pass",
            "session_id": "session-same",
        }
    )

    assert second["ok"] is True
    landed = output_path.read_text(encoding="utf-8")
    assert "second pass" in landed
    receipt = json.loads(Path(second["receipt"]).read_text(encoding="utf-8"))
    assert receipt["session_id"] == "session-same"


def test_dispatch_emit_still_refuses_a_genuinely_different_session(tmp_path):
    """The narrowing above must not relax the peer case: a DIFFERENT
    session's earlier emission is refused exactly as before."""
    plan_path = _write_fixture_plan(tmp_path)
    output_path = tmp_path / "emitted.mjs"

    _dispatch_emit(
        {
            "plan_path": str(plan_path),
            "output_path": str(output_path),
            "description": "first pass",
            "session_id": "session-a",
        }
    )
    before = output_path.read_bytes()

    with pytest.raises(ForeignEmissionError):
        _dispatch_emit(
            {
                "plan_path": str(plan_path),
                "output_path": str(output_path),
                "description": "second pass",
                "session_id": "session-b",
            }
        )

    # The refusal must not have written anything -- session-a's bytes stand.
    assert output_path.read_bytes() == before


def test_dispatch_emit_accepts_plan_and_out_path_spellings(tmp_path):
    """The prep ops upstream spell it `plan`; `out_path` is the guess a reader
    makes from `plan_path`."""
    plan_path = _write_fixture_plan(tmp_path)
    output_path = tmp_path / "out" / "emitted.mjs"
    output_path.parent.mkdir()

    result = _dispatch_emit({"plan": str(plan_path), "out_path": str(output_path)})

    assert result["path"] == str(output_path.resolve())
    assert output_path.is_file()


def test_terminal_commit_script_path_is_repo_root_relative_when_target_root_defaults(tmp_path):
    """With no target_root the containment root falls to the output's parent, which
    used to make `script_path` a bare basename that terminal_commit (it resolves
    against the repo root) could not open."""
    from coordinator_core.ops.dispatch_emit.op import _terminal_commit_script_path

    (tmp_path / ".git").mkdir()
    plans = tmp_path / "docs" / "plans"
    plans.mkdir(parents=True)
    plan = plans / "p.md"
    plan.write_text("x", encoding="utf-8")
    out = plans / "p.workflow.mjs"
    out.write_text("x", encoding="utf-8")

    got = _terminal_commit_script_path(out, None, str(plan), str(plans))
    assert got == "docs/plans/p.workflow.mjs"
    assert (tmp_path / got).is_file()


def test_terminal_commit_script_path_falls_back_to_target_root_outside_the_plan_repo(tmp_path):
    from coordinator_core.ops.dispatch_emit.op import _terminal_commit_script_path

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    plan = repo / "p.md"
    plan.write_text("x", encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    out = elsewhere / "run.mjs"
    out.write_text("x", encoding="utf-8")

    assert _terminal_commit_script_path(out, None, str(plan), str(elsewhere)) == "run.mjs"


def test_zero_waves_error_names_the_rows_read_spine_dropped(tmp_path):
    plan = tmp_path / "all-deferred-plan.md"
    plan.write_text(
        "---\ntitle: x\nstatus: draft\n---\n\n# x\n\n## Tasks\n\n"
        "```yaml plan-tasks\n- id: ONLY\n  title: parked\n  surface: s\n"
        "  deferred: true\n  writes: [a.py]\n```\n",
        encoding="utf-8",
    )
    with pytest.raises(NoWavesError) as excinfo:
        _dispatch_emit({"plan_path": str(plan), "output_path": str(tmp_path / "e.mjs")})
    assert "ONLY (deferred" in str(excinfo.value)


def test_dispatch_emit_research_route_honours_a_given_topic_slug(repo):
    rel = _write_sizing(repo, "--research-class", "corpus", "--research-source", "web")
    reply = _dispatch_emit({"from_sizing": rel, "topic_slug": "my-topic"}, repo)
    assert reply["next_action"]["params"]["topic_slug"] == "my-topic"


def test_dispatch_emit_research_route_refuses_an_unsafe_topic_slug_and_writes_nothing(repo):
    rel = _write_sizing(repo, "--research-class", "corpus", "--research-source", "web")
    before = {p for p in repo.rglob("*") if p.is_file()}
    with pytest.raises(PipelineEmitRefused):
        _dispatch_emit({"from_sizing": rel, "topic_slug": "Bad Slug"}, repo)
    assert {p for p in repo.rglob("*") if p.is_file()} == before


def test_list_form_emit_runs_every_element_inside_one_sizing_memo_scope_and_closes_it(monkeypatch):
    from coordinator_core.ops.dispatch_emit import op as emit_op
    from coordinator_core.ops.dispatch_emit import sizing_fire

    seen: list = []

    def element(_params, repo_root=None, **_kw):
        seen.append(sizing_fire._SIZING_MEMO.get())
        return {"ok": True}

    real = emit_op._dispatch_emit
    monkeypatch.setattr(emit_op, "_dispatch_emit", element)
    try:
        reply = emit_op._emit_list({"emits": [{"a": 1}, {"a": 2}]}, None)
    finally:
        monkeypatch.setattr(emit_op, "_dispatch_emit", real)
    assert reply == {"replies": [{"ok": True}, {"ok": True}]}
    assert len(seen) == 2 and seen[0] is not None and seen[0] is seen[1]
    assert sizing_fire._SIZING_MEMO.get() is None


def test_single_form_emit_opens_no_sizing_memo_scope(monkeypatch):
    from coordinator_core.ops.dispatch_emit import op as emit_op
    from coordinator_core.ops.dispatch_emit import sizing_fire

    seen: list = []

    def body(_params, _repo_root, **_kw):
        seen.append(sizing_fire._SIZING_MEMO.get())
        return {"ok": True}

    monkeypatch.setattr(emit_op, "_unknown_param_refusal", lambda _p: None)
    monkeypatch.setattr(emit_op, "_dispatch_emit_body", body)
    assert emit_op._dispatch_emit({"a": 1}, None) == {"ok": True}
    assert seen == [None]


def test_a_raw_ask_emit_mints_its_token_keyed_by_the_normalized_ask_hash(ask_repo):
    from coordinator_core.ops.dispatch_emit import cli, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
    from coordinator_core.ops.dispatch_emit.extant_work import normalized_ask_hash

    assert cli.main(["--ask", "add a thing", "--repo-root", str(ask_repo)]) == 0
    (run_dir,) = (ask_repo / RECORD_DIR_ROOT).iterdir()
    assert run_token._read_rec(ask_repo, run_dir.name).get("ask_sha256") == normalized_ask_hash("add a thing")


def test_record_file_write_raises_typed_timeout_within_bound_and_abandoned_write_leaves_nothing(tmp_path, monkeypatch):
    import threading
    import time

    from coordinator_core.ops.dispatch_emit import op as emit_op

    gate = threading.Event()
    real_write = Path.write_text

    def _blocked_write(self, *a, **k):
        if self.name.startswith("ask.txt"):
            gate.wait(10)
        return real_write(self, *a, **k)

    monkeypatch.setattr(Path, "write_text", _blocked_write)
    monkeypatch.setattr(emit_op, "RECORD_INPUT_ATTEMPT_SECS", 0.2)
    import shutil

    parent = tmp_path / "rec"
    parent.mkdir()
    target = parent / "ask.txt"
    started = time.monotonic()
    try:
        with pytest.raises(TimeoutError):
            emit_op._write_record_file_bounded(target, "body")
        assert time.monotonic() - started < 1.0
        assert not target.exists()
        shutil.rmtree(parent)
    finally:
        gate.set()
    time.sleep(0.3)
    assert not parent.exists()


def test_a_raw_ask_emit_fails_typed_within_bound_and_rolls_back_while_the_ask_file_write_is_blocked(ask_repo, monkeypatch):
    import shutil
    import threading
    import time

    from coordinator_core.ops.dispatch_emit import cli
    from coordinator_core.ops.dispatch_emit.ask_contract import ASK_TEXT_FILE, RECORD_DIR_ROOT

    gate = threading.Event()
    real_write = Path.write_text

    def _blocked_write(self, *a, **k):
        if self.name.startswith(ASK_TEXT_FILE):
            gate.wait(10)
        return real_write(self, *a, **k)

    monkeypatch.setattr(Path, "write_text", _blocked_write)
    from coordinator_core.ops.dispatch_emit import op as emit_op

    monkeypatch.setattr(emit_op, "RECORD_INPUT_ATTEMPT_SECS", 0.2)
    started = time.monotonic()
    try:
        with pytest.raises(TimeoutError):
            cli.main(["--ask", "add a thing", "--ask-source", "pm", "--repo-root", str(ask_repo)])
        assert time.monotonic() - started < 5.0
    finally:
        gate.set()
    time.sleep(0.3)
    root = ask_repo / RECORD_DIR_ROOT
    assert not root.exists() or not any(root.iterdir())
    shutil.rmtree(root, ignore_errors=True)


def test_an_ask_file_write_stalled_past_the_old_budget_is_retried_and_lands(tmp_path, monkeypatch):
    import threading

    from coordinator_core.ops.dispatch_emit import op as emit_op

    gate = threading.Event()
    calls = []
    real_write = Path.write_text

    def _first_stalls(self, *a, **k):
        if self.name.startswith("ask.md"):
            calls.append(1)
            if len(calls) == 1:
                gate.wait(10)
        return real_write(self, *a, **k)

    monkeypatch.setattr(Path, "write_text", _first_stalls)
    monkeypatch.setattr(emit_op, "RECORD_INPUT_ATTEMPT_SECS", 0.2)
    target = tmp_path / "rec" / "ask.md"
    target.parent.mkdir()
    try:
        emit_op._write_record_file_bounded(target, "the PM ask")
    finally:
        gate.set()
    assert target.read_text(encoding="utf-8") == "the PM ask" and len(calls) == 2


def test_an_ask_file_write_that_never_lands_refuses_naming_nothing_minted_and_resubmit_safe(tmp_path, monkeypatch):
    import threading

    from coordinator_core.ops.dispatch_emit import op as emit_op

    gate = threading.Event()
    real_write = Path.write_text
    monkeypatch.setattr(Path, "write_text", lambda self, *a, **k: gate.wait(10) if self.name.startswith("ask.md") else real_write(self, *a, **k))
    monkeypatch.setattr(emit_op, "RECORD_INPUT_ATTEMPT_SECS", 0.1)
    target = tmp_path / "rec" / "ask.md"
    target.parent.mkdir()
    try:
        with pytest.raises(TimeoutError) as caught:
            emit_op._write_record_file_bounded(target, "the PM ask")
    finally:
        gate.set()
    assert "nothing was minted" in str(caught.value) and "resubmit is safe" in str(caught.value)


def test_record_file_write_lands_on_a_healthy_dir(tmp_path):
    """The parent must pre-exist: the bounded write creates no directory."""
    from coordinator_core.ops.dispatch_emit import op as emit_op

    (tmp_path / "a" / "b").mkdir(parents=True)
    target = tmp_path / "a" / "b" / "ask.txt"
    emit_op._write_record_file_bounded(target, "x\ny")
    assert target.read_bytes() == b"x\ny"


def test_dispatch_emit_research_route_without_block_names_amend_route(repo):
    rel = _write_sizing(repo)
    with pytest.raises(PipelineEmitRefused) as excinfo:
        _dispatch_emit({"from_sizing": rel}, repo)
    assert "sizing-assemble --amend-route" in str(excinfo.value)


def test_dispatch_emit_per_group_without_block_names_amend_route(repo):
    rel = _write_sizing(repo)
    with pytest.raises(PipelineEmitRefused) as excinfo:
        _dispatch_emit({"from_sizing": rel, "per_group": True}, repo)
    assert "sizing-assemble --amend-route" in str(excinfo.value)


def _sibling_layout(tmp_path: Path) -> Path:
    root = tmp_path / "main"
    root.mkdir()
    (root / "src").mkdir()
    sibling = tmp_path / "sibling"
    (sibling / ".git").mkdir(parents=True)
    return root


def test_writes_needing_check_drops_only_cleared_plain_segments(tmp_path):
    from coordinator_core.ops.dispatch_emit.op import _writes_needing_cross_repo_check

    root = _sibling_layout(tmp_path)
    kept = _writes_needing_cross_repo_check(
        ["src/a.py", "src/b/c.py", "sibling/x.py", "sibling/y.py"], root
    )
    assert kept == ["sibling/x.py", "sibling/y.py"]


def test_writes_needing_check_passes_dotdot_and_absolute_through(tmp_path):
    from coordinator_core.ops.dispatch_emit.op import _writes_needing_cross_repo_check

    root = _sibling_layout(tmp_path)
    absolute = str(tmp_path / "elsewhere" / "f.py")
    writes = ["src/a.py", "src/../sibling/z.py", "../sibling/w.py", absolute, "src/ok.py"]
    kept = _writes_needing_cross_repo_check(writes, root)
    assert kept == ["src/../sibling/z.py", "../sibling/w.py", absolute]


def _named_pipeline_script(tmp_path, monkeypatch, *, served: bool) -> str:
    import yaml

    from coordinator_core.bash_guards import _rag_serving
    from coordinator_core.ops.dispatch_emit import op as op_module

    monkeypatch.setattr(_rag_serving, "serves_repo", lambda cwd=None: served)
    content = tmp_path / "content"
    pipelines = content / "pipelines" / "dr"
    pipelines.mkdir(parents=True)
    stage = {
        "id": "plan", "agent_type": "coordinator:research-scout", "model": "haiku",
        "template": "t.md", "output": "{{scratch_dir}}/plan.md", "fan_out": "none",
    }
    doc = {"schema_version": 1, "pipeline": "ragp", "inputs": {"brief": "required"}, "stages": [stage]}
    (pipelines / "ragp.manifest.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    (pipelines / "t.md").write_text("work from {{brief}}", encoding="utf-8")
    monkeypatch.setattr(op_module, "read_content_root", lambda: "doe")
    monkeypatch.setattr(op_module, "content_root_for", lambda _root: content)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "brief.md").write_text("research X", encoding="utf-8")
    reply = op_module._dispatch_emit(
        {"pipeline": "ragp", "brief": "brief.md", "target_root": str(repo), "session_id": "sess-1"}
    )
    return Path(reply["path"]).read_text(encoding="utf-8")


def test_named_pipeline_emit_opens_with_the_prefetch_stage_on_a_served_repo(tmp_path, monkeypatch):
    script = _named_pipeline_script(tmp_path, monkeypatch, served=True)
    assert script.count("label: 'rag-prefetch'") == 1
    assert re.search(r"let _\w+ = '';", script)  # the emitter renames the prefetch block's identifier


def test_named_pipeline_emit_on_an_unserved_repo_emits_no_prefetch(tmp_path, monkeypatch):
    script = _named_pipeline_script(tmp_path, monkeypatch, served=False)
    assert "rag-prefetch" not in script
    assert "_ragBlock" not in script


def test_run_checks_memoized_returns_fresh_list_per_call():
    from coordinator_core.ops.dispatch_emit import op

    first = op._run_checks_memoized("export const x = 1\n")
    first.append("poison")
    second = op._run_checks_memoized("export const x = 1\n")
    assert "poison" not in second
