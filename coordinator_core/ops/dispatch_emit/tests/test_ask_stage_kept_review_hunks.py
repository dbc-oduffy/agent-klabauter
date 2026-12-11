"""A refire carries a halted run's recorded post-checkpoint hunks as the kept-review chunk, or refuses naming drifted ones."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core.invoke.__main__ import _dispatch_argv
from coordinator_core.ipc import get_op_handler
from coordinator_core.ops.dispatch_emit import halted_withheld_index, kept_work, reply_sidecar, resume_snapshot
from coordinator_core.ops.dispatch_emit.ask_stage import _handler
from coordinator_core.ops.dispatch_emit.commit_request import parse_marker
from coordinator_core.ops.dispatch_emit.halt_refire import legacy_input, refire_next_action
from coordinator_core.ops.dispatch_emit.tests.conftest import write_run_scripts
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage import read_stage_reply
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _git
from coordinator_core.ops.requirement_register import row_pin

PLAN_REL = "docs/plans/p.md"
RUN = "r2"
KEPT_RUN = "r1"
HUNKS = ("src/a.py", "src/b.py", "src/c.py")


def _plan(tmp_path: Path, writes: str = "docs/x/C1.md") -> None:
    (tmp_path / ".git").mkdir(exist_ok=True)
    rows = f"- id: C1\n  title: tC1\n  change_kind: doc-edit\n  surface: {writes}\n  writes:\n    - {writes}\n"
    plan = tmp_path / PLAN_REL
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(
        f"---\ntitle: p\n---\n\n# p\n\n## Tasks\n\n```yaml plan-tasks\n{rows}```\n", encoding="utf-8", newline="\n"
    )


FOREIGN = (
    "docs/plans/2026-11/peer-a.md",
    "docs/plans/2026-11/peer-b.md",
    "tu-timing-inmemory.tu-timing.jsonl",
)


def _record(tmp_path: Path, run: str, paths=HUNKS, manifest: bool = True) -> dict:
    blobs = {}
    for rel in paths:
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f"bytes {rel}", encoding="utf-8", newline="\n")
        blobs[rel] = kept_work.fingerprint(tmp_path, rel)
    rdir = tmp_path / "state/warp" / run
    kept_work.write(rdir, {}, None, post_checkpoint=blobs)
    if manifest:
        own = {p: b for p, b in blobs.items() if p in HUNKS}
        (rdir / "manifest.json").write_text(json.dumps({"write_baseline": own}), encoding="utf-8")
    return blobs


def _stage(tmp_path: Path, run: str = RUN, kept_run: str | None = KEPT_RUN) -> dict:
    resume_snapshot.write(tmp_path, run, PLAN_REL, [], ["C1"], kept_run=kept_run)
    return read_stage_reply(
        tmp_path, _handler({"run_id": run, "plan_path": PLAN_REL, "only_rows": ["C1"]}, repo_root=tmp_path)
    )


def _request(tmp_path: Path, run: str = RUN):
    text = (tmp_path / "scratch/warp" / run / "commit-request.txt").read_text(encoding="utf-8")
    return parse_marker(text)


def _kept_review(req):
    return [c for c in req.chunks if c.id == "kept-review"]


def _assert_refire_refuses_without_kept_ownership(tmp_path, manifest_bytes):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "core.autocrlf", "false")
    _plan(tmp_path)
    recorded = _record(tmp_path, KEPT_RUN)
    _git(tmp_path, "add", "--", *HUNKS)
    owned = HUNKS[1]
    (tmp_path / owned).write_bytes(b"unaccounted owned drift\r\n")
    kept_manifest = tmp_path / "state/warp" / KEPT_RUN / "manifest.json"
    if manifest_bytes is None:
        kept_manifest.unlink(missing_ok=True)
    else:
        kept_manifest.write_bytes(manifest_bytes)

    assert resume_snapshot.write(tmp_path, RUN, PLAN_REL, [], ["C1"], kept_run=KEPT_RUN)
    write_run_scripts(tmp_path, RUN)
    before = {path: (tmp_path / path).read_bytes() for path in HUNKS}
    index = _git(tmp_path, "ls-files", "--stage", "--", *HUNKS)
    assert len(index.splitlines()) == len(HUNKS)
    assert recorded[owned] in index

    result = _refire(tmp_path, only_rows=["C1"])

    assert {path: (tmp_path / path).read_bytes() for path in HUNKS} == before
    assert _git(tmp_path, "ls-files", "--stage", "--", *HUNKS) == index
    assert "manifest_handle" not in result, result
    error = result.get("error", "")
    assert error.startswith("kept-hunks-drifted:"), result
    assert f"{owned} (recorded {recorded[owned]})" in error


def test_ordinary_refire_refuses_owned_drift_with_missing_kept_manifest(tmp_path):
    _assert_refire_refuses_without_kept_ownership(tmp_path, None)


def test_ordinary_refire_refuses_owned_drift_with_malformed_kept_manifest(tmp_path):
    _assert_refire_refuses_without_kept_ownership(
        tmp_path,
        b'{"rows":[{"id":"C1","writes":["docs/x/C1.md"]}],"review_declared_paths":[null]}',
    )


def test_a_same_id_refire_carries_matching_hunks_as_kept_review(tmp_path):
    _plan(tmp_path)
    _record(tmp_path, RUN, manifest=False)
    reply = _stage(tmp_path, kept_run=None)
    assert "error" not in reply, reply
    (chunk,) = _kept_review(_request(tmp_path))
    assert chunk.title == "kept post-checkpoint hunks"
    assert chunk.report in (None, "")
    assert tuple(chunk.paths) == HUNKS
    assert set(HUNKS) <= set(reply["review_declared_paths"])


def test_one_edited_file_refuses_naming_it_and_its_blob(tmp_path):
    _plan(tmp_path)
    blobs = _record(tmp_path, KEPT_RUN)
    (tmp_path / HUNKS[1]).write_text("edited", encoding="utf-8")
    reply = _stage(tmp_path)
    assert reply["error"].startswith("kept-hunks-drifted:")
    assert HUNKS[1] in reply["error"] and blobs[HUNKS[1]] in reply["error"]
    assert HUNKS[0] not in reply["error"]


def _peer_claims(tmp_path: Path, monkeypatch, *paths: str) -> None:
    import time

    from coordinator_core.ops.dispatch_emit import live_run_index, run_token

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    run_token.mint(tmp_path, "peer", "s.mjs", marker=True, session_id="sess-peer", sizing_rel=None)
    live_run_index.stage(tmp_path, "peer", list(paths), time.time())


def _notes(tmp_path: Path, run: str = RUN) -> list[dict]:
    f = tmp_path / "state/warp" / run / "notes.jsonl"
    return [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines()] if f.exists() else []


def test_a_peer_edited_shared_path_stages_records_the_drift_and_stays_untouched(tmp_path, monkeypatch):
    _plan(tmp_path)
    _record(tmp_path, KEPT_RUN)
    _peer_claims(tmp_path, monkeypatch, HUNKS[1])
    (tmp_path / HUNKS[1]).write_text("peer edit", encoding="utf-8")
    reply = _stage(tmp_path)
    assert "error" not in reply, reply
    (chunk,) = _kept_review(_request(tmp_path))
    assert tuple(chunk.paths) == (HUNKS[0], HUNKS[2])
    assert (tmp_path / HUNKS[1]).read_text(encoding="utf-8") == "peer edit"
    (note,) = [n for n in _notes(tmp_path) if n.get("kept_shared_drift")]
    assert note["kept_shared_drift"] == HUNKS[1] and note["owner_run"] == "peer"


def test_an_owned_path_drifting_still_refuses_beside_a_shared_one(tmp_path, monkeypatch):
    _plan(tmp_path)
    _record(tmp_path, KEPT_RUN)
    _peer_claims(tmp_path, monkeypatch, HUNKS[1])
    (tmp_path / HUNKS[1]).write_text("peer edit", encoding="utf-8")
    (tmp_path / HUNKS[2]).write_text("own drift", encoding="utf-8")
    reply = _stage(tmp_path)
    assert reply["error"].startswith("kept-hunks-drifted:")
    assert HUNKS[2] in reply["error"] and HUNKS[1] not in reply["error"]


def _halt_holding(tmp_path: Path, run: str, *paths: str) -> None:
    rd = tmp_path / "state" / "warp" / run
    rd.mkdir(parents=True, exist_ok=True)
    marker = {"status": "halted", "run_artifacts": {"withheld": {p: "kept" for p in paths}}}
    (rd / "halted.json").write_text(json.dumps(marker), encoding="utf-8")


def test_a_halted_peer_holding_the_drifted_path_is_the_shared_owner(tmp_path):
    _plan(tmp_path)
    _record(tmp_path, RUN, manifest=False)
    _halt_holding(tmp_path, "peer-halted", HUNKS[1])
    (tmp_path / HUNKS[1]).write_text("peer edit", encoding="utf-8")
    reply = _stage(tmp_path, kept_run=None)
    assert "error" not in reply, reply
    (chunk,) = _kept_review(_request(tmp_path))
    assert tuple(chunk.paths) == (HUNKS[0], HUNKS[2])
    (note,) = [n for n in _notes(tmp_path) if n.get("kept_shared_drift")]
    assert note["owner_run"] == "peer-halted"


@pytest.mark.spawns_process
@pytest.mark.parametrize("manifest", [True, False], ids=["known-owned", "no-manifest"])
def test_a_sole_halted_claimant_cannot_explain_known_owned_drift(tmp_path, manifest):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "core.autocrlf", "false")
    _plan(tmp_path)
    recorded = _record(tmp_path, KEPT_RUN, manifest=manifest)
    _git(tmp_path, "add", "--", *HUNKS)
    index = _git(tmp_path, "ls-files", "--stage", "--", *HUNKS)
    drifted = HUNKS[1]
    assert recorded[drifted] in index
    peer = "peer-halted"
    _halt_holding(tmp_path, peer, drifted)
    halted_withheld_index.add_run(tmp_path, peer, [drifted])
    (tmp_path / drifted).write_bytes(b"unexplained live edit\r\n")
    live = {path: (tmp_path / path).read_bytes() for path in HUNKS}
    assert resume_snapshot.write(tmp_path, RUN, PLAN_REL, [], ["C1"], kept_run=KEPT_RUN)
    write_run_scripts(tmp_path, RUN)

    reply = _refire(tmp_path, only_rows=["C1"])

    assert {path: (tmp_path / path).read_bytes() for path in HUNKS} == live
    assert _git(tmp_path, "ls-files", "--stage", "--", *HUNKS) == index
    notes = [note for note in _notes(tmp_path) if note.get("kept_shared_drift") == drifted]
    if manifest:
        assert "manifest_handle" not in reply, reply
        error = reply.get("error", "")
        assert error.startswith("kept-hunks-drifted:"), reply
        assert f"{drifted} (recorded {recorded[drifted]})" in error
        assert notes == []
    else:
        assert "manifest_handle" in reply, reply
        staged = reply_sidecar.read_reply(tmp_path, reply["manifest_handle"])
        assert drifted not in staged["review_declared_paths"]
        (chunk,) = _kept_review(_request(tmp_path))
        assert tuple(chunk.paths) == (HUNKS[0], HUNKS[2])
        (note,) = notes
        assert note["owner_run"] == peer


def test_drift_on_a_path_only_the_resumed_kept_run_holds_still_refuses(tmp_path):
    _plan(tmp_path)
    _record(tmp_path, KEPT_RUN)
    _halt_holding(tmp_path, KEPT_RUN, HUNKS[1])
    (tmp_path / HUNKS[1]).write_text("own drift", encoding="utf-8")
    reply = _stage(tmp_path, kept_run=KEPT_RUN)
    assert reply["error"].startswith("kept-hunks-drifted:")
    assert HUNKS[1] in reply["error"]
    assert not [n for n in _notes(tmp_path) if n.get("kept_shared_drift")]


def test_moved_unclaimed_foreign_paths_stage_untouched_and_out_of_the_chunk(tmp_path):
    _plan(tmp_path)
    _record(tmp_path, KEPT_RUN, paths=(*HUNKS, *FOREIGN))
    for rel in FOREIGN:
        (tmp_path / rel).write_text("peer landed", encoding="utf-8")
    reply = _stage(tmp_path)
    assert "error" not in reply, reply
    (chunk,) = _kept_review(_request(tmp_path))
    assert tuple(chunk.paths) == HUNKS
    assert all((tmp_path / rel).read_text(encoding="utf-8") == "peer landed" for rel in FOREIGN)
    noted = {n["kept_shared_drift"]: n["owner_run"] for n in _notes(tmp_path) if n.get("kept_shared_drift")}
    assert noted == {rel: "unclaimed" for rel in FOREIGN}


def test_foreign_drift_does_not_excuse_a_moved_manifest_path(tmp_path):
    _plan(tmp_path)
    _record(tmp_path, KEPT_RUN, paths=(*HUNKS, *FOREIGN))
    (tmp_path / FOREIGN[0]).write_text("peer landed", encoding="utf-8")
    (tmp_path / HUNKS[1]).write_text("own drift", encoding="utf-8")
    error = _stage(tmp_path)["error"]
    assert error.startswith("kept-hunks-drifted:")
    assert HUNKS[1] in error and FOREIGN[0] not in error


@pytest.mark.spawns_process
def test_a_manifest_refuses_row_write_drift_and_excludes_review_only_drift(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "core.autocrlf", "false")
    _plan(tmp_path)
    paths = (*HUNKS, *FOREIGN)
    blobs = _record(tmp_path, KEPT_RUN, paths=paths, manifest=False)
    _git(tmp_path, "add", "--", *paths)
    index = _git(tmp_path, "ls-files", "--stage", "--", *paths)
    doc = {"rows": [{"id": "C1", "writes": [HUNKS[0], HUNKS[1]]}], "review_declared_paths": [HUNKS[2]]}
    (tmp_path / "state/warp" / KEPT_RUN / "manifest.json").write_text(json.dumps(doc), encoding="utf-8")
    _halt_holding(tmp_path, "peer-halted", HUNKS[0], HUNKS[2])
    (tmp_path / HUNKS[0]).write_text("own drift", encoding="utf-8")
    (tmp_path / HUNKS[2]).write_text("reviewed peer edit", encoding="utf-8")
    (tmp_path / FOREIGN[0]).write_text("peer landed", encoding="utf-8")
    live = {rel: (tmp_path / rel).read_bytes() for rel in paths}
    assert resume_snapshot.write(tmp_path, RUN, PLAN_REL, [], ["C1"], kept_run=KEPT_RUN)
    write_run_scripts(tmp_path, RUN)

    result = _refire(tmp_path, only_rows=["C1"])

    assert {rel: (tmp_path / rel).read_bytes() for rel in paths} == live
    assert _git(tmp_path, "ls-files", "--stage", "--", *paths) == index
    assert "manifest_handle" not in result, result
    error = result.get("error", "")
    assert error.startswith("kept-hunks-drifted:"), result
    assert f"{HUNKS[0]} (recorded {blobs[HUNKS[0]]})" in error
    assert HUNKS[2] not in error and FOREIGN[0] not in error
    noted = {n["kept_shared_drift"]: n["owner_run"] for n in _notes(tmp_path) if n.get("kept_shared_drift")}
    assert noted == {HUNKS[2]: "peer-halted", FOREIGN[0]: "unclaimed"}


def test_a_record_with_no_manifest_keeps_every_recorded_path_owned(tmp_path):
    _plan(tmp_path)
    _record(tmp_path, KEPT_RUN, manifest=False)
    (tmp_path / HUNKS[1]).write_text("edited", encoding="utf-8")
    assert HUNKS[1] in _stage(tmp_path)["error"]


@pytest.mark.parametrize("invalid", ["{", "[]", '{"review_declared_paths":[null]}'])
def test_an_invalid_kept_manifest_cannot_classify_drift_as_foreign(tmp_path, invalid):
    _plan(tmp_path)
    _record(tmp_path, KEPT_RUN)
    kept = tmp_path / "state/warp" / KEPT_RUN
    (kept / "manifest.json").write_text(invalid, encoding="utf-8")
    peer = tmp_path / "state/warp" / "other-kept"
    peer.mkdir()
    (peer / "manifest.json").write_text("{}", encoding="utf-8")
    assert kept_work.manifest_paths([peer, kept]) is None
    (tmp_path / HUNKS[1]).write_text("edited", encoding="utf-8")
    error = _stage(tmp_path)["error"]
    assert error.startswith("kept-hunks-drifted:")
    assert HUNKS[1] in error


@pytest.mark.parametrize("damage", ["truncated", "invalid-entry", "invalid-utf8", "unreadable"])
@pytest.mark.parametrize("halted_claimant", [False, True])
def test_damaged_widening_cannot_explain_checkpoint_drift(tmp_path, damage, halted_claimant):
    from coordinator_core.ops.dispatch_emit import in_run_widen

    _plan(tmp_path)
    widened_path = FOREIGN[0]
    recorded = _record(tmp_path, KEPT_RUN, paths=(*HUNKS, widened_path))
    kept = tmp_path / "state/warp" / KEPT_RUN
    widen_file = kept / in_run_widen.WIDEN_RECORD_NAME
    if damage == "unreadable":
        widen_file.mkdir()
    else:
        widen_file.write_bytes({
            "truncated": b'{"row":"C0","path":',
            "invalid-entry": b'{"row":"C0","path":null}\n',
            "invalid-utf8": b"\xff\n",
        }[damage])
    if halted_claimant:
        _halt_holding(tmp_path, "peer-halted", widened_path)
    live = b"unexplained edit\n"
    (tmp_path / widened_path).write_bytes(live)

    reply = _stage(tmp_path)

    error = reply.get("error", "")
    assert error.startswith("kept-hunks-drifted:"), reply
    assert f"{widened_path} (recorded {recorded[widened_path]})" in error
    assert (tmp_path / widened_path).read_bytes() == live
    assert not [note for note in _notes(tmp_path) if note.get("kept_shared_drift")]


def test_a_recorded_path_absent_from_the_tree_refuses(tmp_path):
    _plan(tmp_path)
    _record(tmp_path, KEPT_RUN)
    (tmp_path / HUNKS[2]).unlink()
    assert HUNKS[2] in _stage(tmp_path)["error"]


def test_a_fresh_id_refire_reads_the_kept_run_record(tmp_path):
    _plan(tmp_path)
    _record(tmp_path, KEPT_RUN)
    reply = _stage(tmp_path, kept_run=KEPT_RUN)
    assert "error" not in reply, reply
    (chunk,) = _kept_review(_request(tmp_path))
    assert tuple(chunk.paths) == HUNKS


def test_a_path_a_staged_row_declares_is_not_duplicated(tmp_path):
    _plan(tmp_path, writes=HUNKS[0])
    _record(tmp_path, KEPT_RUN)
    (tmp_path / HUNKS[0]).write_text("row will rewrite", encoding="utf-8")
    reply = _stage(tmp_path)
    assert "error" not in reply, reply
    req = _request(tmp_path)
    (chunk,) = _kept_review(req)
    assert tuple(chunk.paths) == HUNKS[1:]
    assert sum(HUNKS[0] in c.paths for c in req.chunks) == 1


def test_no_recorded_post_checkpoint_leaves_the_request_unchanged(tmp_path):
    _plan(tmp_path)
    assert "error" not in _stage(tmp_path)
    assert _kept_review(_request(tmp_path)) == []


REPIN_SIZING = "state/sizings/repin.yaml"
UMBRELLA = "docs/plans/2026-11/2026-11-29-hnd-predecessor-recovery-unimatrix-1618d1.md"
WARM_REPLACEMENT = "coordinator_core/warm/tests/test_driver_owner_replacement.py"
CODEX_RESTORATION = "docs/plans/2026-11/2026-11-29-hnd-restore-codex-unimatrix-comms-a6e3a4.md"
OLD_R5_PIN = "sha256:fe1ac929317d82eb9d198514b69b0a7602b3bf40c8d25a3b94ec601b646fa656"
NEW_R5_PIN = "sha256:ec5912bd1fadd806b391e53eecb720b807d33ec6adfebc56674b6046986668ae"
NEW_R5 = (
    '"That field tells the reviewer whether Claude was signed in at that moment." '
    "this is stupid.  if Claude wasn't signed in, and Claude was trying to run the process, "
    "then the system wouldn't even work"
)
R1 = "Unchanged launcher requirement"
MUSE_TITLE = (
    "Verify ordinary Windows interactive Muse from example-retrieval-repo using the genuine session identity and EM grant "
    "through actual workflow.fire of retained plan-only validation 25d533. Preserve the caller and workspace "
    "binding. Test missing and foreign grants. Report native planning receipt; do not submit the 46-task handoff."
)
MUSE_WRITES = ["coordinator/bin/muse-coordinator.py", "coordinator/bin/tests/test_muse_coordinator.py"]
MUSE_ROW = (
    f"- id: C8\n  title: {MUSE_TITLE}\n  change_kind: script-edit\n"
    f"  surface: {MUSE_WRITES[0]}\n  writes: {json.dumps(MUSE_WRITES)}\n"
)


def _registered(repo, method, **params):
    handler = get_op_handler(method)
    assert handler is not None, method
    return handler(params, repo_root=repo / ".git")


def _refire(repo, run=RUN, **params):
    args = {"run_id": run, "plan_path": PLAN_REL, "writes": ["docs/x/C1.md"], **params}
    stdout, stderr, code = _dispatch_argv(
        ["dispatch.ask_stage", json.dumps(args)], str(repo), allow_warm=False,
    )
    result = json.loads(stdout)["result"]
    assert code == (1 if "error" in result else 0), (code, stdout, stderr)
    return result


def test_dispatch_ask_stage_exits_1_on_error_reply_and_0_on_success(tmp_path):
    def fire(repo):
        args = {"run_id": RUN, "plan_path": PLAN_REL, "writes": ["docs/x/C1.md"], "only_rows": ["C1"]}
        stdout, _stderr, code = _dispatch_argv(["dispatch.ask_stage", json.dumps(args)], str(repo), allow_warm=False)
        return code, json.loads(stdout)["result"]

    good = tmp_path / "good"
    good.mkdir()
    _plan(good)
    _record(good, RUN, manifest=False)
    code, reply = fire(good)
    assert "error" not in reply, reply
    assert code == 0

    bad = tmp_path / "bad"
    bad.mkdir()
    _plan(bad)
    blobs = _record(bad, KEPT_RUN)
    (bad / HUNKS[1]).write_text("edited", encoding="utf-8")
    assert resume_snapshot.write(bad, RUN, PLAN_REL, [], ["C1"], kept_run=KEPT_RUN)
    write_run_scripts(bad, RUN)
    code, reply = fire(bad)
    assert reply["error"].startswith("kept-hunks-drifted:"), reply
    assert code == 1


def _repin_halt(repo, action):
    return _registered(repo, "dispatch.terminal_commit", run_id=KEPT_RUN, script_path="run.mjs", halted_by={
        "halted": "refusal",
        "reason": "REGISTER:register-pin-drift",
        "next_action": action,
    })


def _write_owned_plan_manifest(record, plan_blob):
    (record / "manifest.json").write_text(
        json.dumps({"write_baseline": {PLAN_REL: plan_blob}, "review_declared_paths": [PLAN_REL]}),
        encoding="utf-8",
    )


def _sibling_commit(repo, path, contents, message):
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(contents)
    _git(repo, "add", "--", path)
    _git(repo, "commit", "-qm", message, "--", path)
    return _git(repo, "rev-parse", "HEAD").strip(), _git(repo, "ls-tree", "HEAD", "--", path), contents


def _assert_sibling_commit(repo, path, saved):
    commit, entry, contents = saved
    _git(repo, "merge-base", "--is-ancestor", commit, "HEAD")
    assert _git(repo, "ls-tree", "HEAD", "--", path) == entry
    assert (repo / path).read_bytes() == contents


@pytest.fixture
def audited_repin(tmp_path, monkeypatch, request):
    newline = getattr(request, "param", "\n")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr(
        "coordinator_core.ops.dispatch_emit.run_push.nudge_push", lambda *args, **kwargs: {}
    )
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "core.autocrlf", "false")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "commit.gpgsign", "false")
    (tmp_path / "archive").mkdir()
    (tmp_path / "run.mjs").write_text("// staged run\n", encoding="utf-8")
    _plan(tmp_path)
    plan = tmp_path / PLAN_REL
    seed = plan.read_text(encoding="utf-8").replace(
        "title: p\n",
        "title: p\nstatus: executing\nregister_claims:\n"
        f"  sizing: {REPIN_SIZING}\n"
        '  rows: ["R1", "R5"]\n'
        f"  pins: {json.dumps({'R1': row_pin(R1), 'R5': OLD_R5_PIN})}\n",
    )
    sizing = tmp_path / REPIN_SIZING
    sizing.parent.mkdir(parents=True)
    sizing.write_text(
        "requirement_register:\n  rows:\n"
        f"  - id: R1\n    source_text: {R1}\n"
        f"  - id: R5\n    source_text: {json.dumps(NEW_R5)}\n",
        encoding="utf-8", newline="\n",
    )
    _git(tmp_path, "add", "--", PLAN_REL, REPIN_SIZING)
    _git(tmp_path, "commit", "-qm", "Seed launcher")
    umbrella = tmp_path / UMBRELLA
    umbrella.parent.mkdir(parents=True)
    umbrella.write_bytes(b"---\ntitle: Umbrella\n---\n\nPeer draft at halt.\n")
    umbrella_at_halt = kept_work.fingerprint(tmp_path, UMBRELLA)

    checkpoint = (seed + "\nCheckpoint review.\n").replace("\n", newline).encode("utf-8")
    corrected = checkpoint.replace(OLD_R5_PIN.encode(), NEW_R5_PIN.encode())
    plan.write_bytes(checkpoint)
    record = tmp_path / "state/warp" / KEPT_RUN
    record.mkdir(parents=True)
    _write_owned_plan_manifest(record, _git(tmp_path, "rev-parse", f"HEAD:{PLAN_REL}").strip())
    call = {"plan": PLAN_REL, "premise_check": {"verdict": "OK"}}
    action = refire_next_action(
        call='coordinator-invoke engine_ask.submit \'{"resume_run_id":"r1"}\'',
        run_id=KEPT_RUN, sizing=REPIN_SIZING, halted="refusal",
        input=legacy_input({"kind": "repin_register", "op": "plan.repin_register", "params": call}),
    )
    halt = _repin_halt(tmp_path, action)
    assert halt["committed"] is True, halt
    kept = kept_work.read(record)[kept_work.POST_CHECKPOINT_KEY]
    assert kept.get(PLAN_REL) == kept_work.blob_sha(checkpoint), halt
    assert _git(tmp_path, "cat-file", "-t", kept[PLAN_REL]).strip() == "blob"
    assert json.loads((record / "halted.json").read_bytes())["next_action"]["input"] == action["input"]
    assert plan.read_bytes() == checkpoint
    receipt = _registered(tmp_path, "plan.repin_register", **call)
    assert receipt["exit_code"] == 0 and receipt["applied"], receipt
    assert receipt["repinned"] == [{
        "id": "R5", "pinned": OLD_R5_PIN, "current": NEW_R5_PIN,
    }]
    assert plan.read_bytes() == corrected
    assert _git(tmp_path, "hash-object", "-w", PLAN_REL).strip() == kept_work.blob_sha(corrected)
    kept_work.write(record, {}, None, post_checkpoint={**kept, UMBRELLA: umbrella_at_halt})
    umbrella_commit = _sibling_commit(
        tmp_path, UMBRELLA, b"---\ntitle: Umbrella\n---\n\nPeer plan landed.\n", "Land unrelated umbrella",
    )

    audit = record / "notes.jsonl"
    audit.write_text(json.dumps({
        "note": (
            f"Stage refused changed kept paths. Owned plan {kept[PLAN_REL]} to "
            f"{kept_work.blob_sha(corrected)} differs solely by audited R5 register_claims.pins repin."
        ),
        "at": datetime.now(timezone.utc).isoformat(),
    }) + "\n", encoding="utf-8")
    assert resume_snapshot.write(tmp_path, RUN, PLAN_REL, [], ["C1"], kept_run=KEPT_RUN)
    write_run_scripts(tmp_path, RUN, "post-muse")
    return checkpoint, corrected, umbrella_commit


def _assert_audited_recovery(repo, corrected, umbrella_commit):
    index = _git(repo, "ls-files", "--stage", "--", PLAN_REL, UMBRELLA)
    before_notes = _notes(repo)
    reply = _refire(repo, only_rows=["C1"])
    assert (repo / PLAN_REL).read_bytes() == corrected
    _assert_sibling_commit(repo, UMBRELLA, umbrella_commit)
    assert _git(repo, "ls-files", "--stage", "--", PLAN_REL, UMBRELLA) == index
    assert "manifest_handle" in reply, reply
    manifest = reply_sidecar.read_reply(repo, reply["manifest_handle"])
    assert [row["id"] for row in manifest["rows"]] == ["C1"]
    (chunk,) = _kept_review(_request(repo))
    assert tuple(chunk.paths) == (PLAN_REL,)
    assert PLAN_REL in manifest["review_declared_paths"]
    assert UMBRELLA not in manifest["review_declared_paths"]
    staged_notes = _notes(repo)
    (note,) = [n for n in staged_notes[len(before_notes):] if n.get("kept_shared_drift") == UMBRELLA]
    assert note["owner_run"] == "unclaimed"
    again = _refire(repo, only_rows=["C1"])
    assert again["already_staged"] is True and again["manifest_handle"] == reply["manifest_handle"]
    assert not any(n.get("kept_shared_drift") == UMBRELLA for n in _notes(repo)[len(staged_notes):])
    assert (repo / PLAN_REL).read_bytes() == corrected
    _assert_sibling_commit(repo, UMBRELLA, umbrella_commit)
    assert _git(repo, "ls-files", "--stage", "--", PLAN_REL, UMBRELLA) == index


@pytest.mark.spawns_process
@pytest.mark.parametrize("audited_repin", ["\n", "\r\n"], indirect=True, ids=["lf", "crlf"])
def test_audited_r5_repin_stages_idempotently(tmp_path, audited_repin):
    _, corrected, umbrella_commit = audited_repin
    _assert_audited_recovery(tmp_path, corrected, umbrella_commit)


@pytest.mark.spawns_process
def test_audited_r5_repin_stages_from_an_unstamped_halt(tmp_path, audited_repin):
    _, corrected, umbrella_commit = audited_repin
    marker = tmp_path / "state/warp" / KEPT_RUN / "halted.json"
    context = json.loads(marker.read_bytes())
    context.pop("halt_id", None)
    marker.write_text(json.dumps(context), encoding="utf-8")
    _assert_audited_recovery(tmp_path, corrected, umbrella_commit)


@pytest.mark.spawns_process
@pytest.mark.parametrize("owned_edit", [False, True], ids=["preserves-siblings", "refuses-owned-edit"])
def test_successive_launcher_recoveries(tmp_path, audited_repin, owned_edit):
    """Replay a5d48796 before 2773c2c3 using their recorded paths in a portable Git repo."""
    checkpoint, corrected, umbrella_commit = audited_repin
    plan = tmp_path / PLAN_REL
    if owned_edit:
        candidate = corrected + b"\nUnaccounted body edit at first recovery.\n"
        plan.write_bytes(candidate)
        index = _git(tmp_path, "ls-files", "--stage", "--", PLAN_REL, UMBRELLA)
        refused = _refire(tmp_path, only_rows=["C1"])
        assert "manifest_handle" not in refused, refused
        error = refused.get("error", "")
        assert error.startswith("kept-hunks-drifted:"), refused
        assert f"{PLAN_REL} (recorded {kept_work.blob_sha(checkpoint)})" in error
        assert UMBRELLA not in error
        assert plan.read_bytes() == candidate
        _assert_sibling_commit(tmp_path, UMBRELLA, umbrella_commit)
        assert _git(tmp_path, "ls-files", "--stage", "--", PLAN_REL, UMBRELLA) == index
        plan.write_bytes(corrected)
    _assert_audited_recovery(tmp_path, corrected, umbrella_commit)
    newline = "\r\n" if b"\r\n" in checkpoint else "\n"
    current = corrected.replace(
        ("```" + newline + newline + "Checkpoint review.").encode(),
        (MUSE_ROW.replace("\n", newline) + "```" + newline + newline + "Checkpoint review.").encode(),
    )
    assert current != corrected
    plan.write_bytes(current)
    landed = _registered(
        tmp_path, "dispatch.terminal_commit", run_id=RUN, script_path=f"scratch/warp/{RUN}.workflow.mjs",
        halted_by={"halted": "refusal", "reason": "Stage refused", "plan": PLAN_REL},
    )
    assert landed["committed"] is True, landed
    _git(tmp_path, "commit", "-qm", "Land the later C8 Muse task", "--", PLAN_REL)
    assert _git(tmp_path, "rev-parse", f"HEAD:{PLAN_REL}").strip() == kept_work.blob_sha(current)
    _assert_sibling_commit(tmp_path, UMBRELLA, umbrella_commit)

    later_run = "post-muse"
    checkpoint_blobs = {PLAN_REL: kept_work.blob_sha(current)}
    for sibling in (WARM_REPLACEMENT, CODEX_RESTORATION):
        path = tmp_path / sibling
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"Peer draft at second checkpoint.\n")
        checkpoint_blobs[sibling] = kept_work.fingerprint(tmp_path, sibling)
    record = tmp_path / "state/warp" / RUN
    kept_work.write(record, {}, None, post_checkpoint=checkpoint_blobs)
    _write_owned_plan_manifest(record, checkpoint_blobs[PLAN_REL])
    assert resume_snapshot.write(tmp_path, later_run, PLAN_REL, [], ["C1", "C8"], kept_run=RUN)
    _halt_holding(tmp_path, "warm-peer", WARM_REPLACEMENT)
    halted_withheld_index.add_run(tmp_path, "warm-peer", [WARM_REPLACEMENT])
    warm_commit = _sibling_commit(
        tmp_path, WARM_REPLACEMENT, b"def test_replacement():\n    assert True\n", "Land warm replacement test",
    )
    restoration_commit = _sibling_commit(
        tmp_path, CODEX_RESTORATION, b"---\ntitle: Codex restoration\n---\n", "Land Codex restoration plan",
    )
    candidate = current + b"\nUnaccounted body edit.\n" if owned_edit else current
    plan.write_bytes(candidate)
    head = _git(tmp_path, "rev-parse", "HEAD")
    recovered_paths = (PLAN_REL, UMBRELLA, WARM_REPLACEMENT, CODEX_RESTORATION)
    index = _git(tmp_path, "ls-files", "--stage", "--", *recovered_paths)
    later = _refire(tmp_path, run=later_run, only_rows=["C1", "C8"])
    if owned_edit:
        error = later["error"]
        assert error.startswith("kept-hunks-drifted:")
        assert PLAN_REL in error and checkpoint_blobs[PLAN_REL] in error
        assert WARM_REPLACEMENT not in error and CODEX_RESTORATION not in error
    else:
        assert "manifest_handle" in later, later
        later_manifest = reply_sidecar.read_reply(tmp_path, later["manifest_handle"])
        assert [row["id"] for row in later_manifest["rows"]] == ["C1", "C8"], later
        muse = later_manifest["rows"][1]
        assert muse["writes"] == MUSE_WRITES
        assert MUSE_TITLE in (tmp_path / muse["brief_path"]).read_text(encoding="utf-8")
        assert {WARM_REPLACEMENT, CODEX_RESTORATION}.isdisjoint(later_manifest["review_declared_paths"])
        again = _refire(tmp_path, run=later_run, only_rows=["C1", "C8"])
        assert again["already_staged"] is True and again["manifest_handle"] == later["manifest_handle"]
    noted = {n["kept_shared_drift"]: n["owner_run"] for n in _notes(tmp_path, later_run) if n.get("kept_shared_drift")}
    assert noted == {WARM_REPLACEMENT: "warm-peer", CODEX_RESTORATION: "unclaimed"}
    assert plan.read_bytes() == candidate
    assert _git(tmp_path, "rev-parse", "HEAD") == head
    assert _git(tmp_path, "ls-files", "--stage", "--", *recovered_paths) == index
    _assert_sibling_commit(tmp_path, UMBRELLA, umbrella_commit)
    _assert_sibling_commit(tmp_path, WARM_REPLACEMENT, warm_commit)
    _assert_sibling_commit(tmp_path, CODEX_RESTORATION, restoration_commit)


@pytest.mark.spawns_process
@pytest.mark.parametrize("change", [
    "missing-audit", "stale-audit", "missing-run-stage", "wrong-run", "wrong-path", "wrong-blob",
    "body-edit", "other-pin", "line-endings",
])
def test_refire_refuses_unaccounted_owned_plan_drift(tmp_path, audited_repin, change):
    checkpoint, corrected, umbrella_commit = audited_repin
    plan = tmp_path / PLAN_REL
    record = tmp_path / "state/warp" / KEPT_RUN
    audit = record / "notes.jsonl"
    marker = record / "halted.json"
    if change == "missing-audit":
        audit.unlink()
    elif change == "stale-audit":
        note, = _notes(tmp_path, KEPT_RUN)
        audit.write_text(json.dumps({**note, "at": "2000-01-01T00:00:00Z"}) + "\n", encoding="utf-8")
    elif change == "missing-run-stage":
        context = json.loads(marker.read_bytes())
        context.pop("halt_id", None)
        marker.write_text(json.dumps(context), encoding="utf-8")
        stage_file = record / "run-stage.json"
        assert stage_file.is_file(), sorted(p.name for p in record.iterdir())
        stage_file.unlink()
    elif change == "wrong-run":
        other = tmp_path / "state/warp" / "other"
        other.mkdir()
        audit.rename(other / "notes.jsonl")
    elif change == "wrong-path":
        context = json.loads(marker.read_bytes())
        context["next_action"]["input"]["params"]["plan"] = UMBRELLA
        marker.write_text(json.dumps(context), encoding="utf-8")
    elif change == "wrong-blob":
        audit.write_bytes(audit.read_bytes().replace(
            kept_work.blob_sha(checkpoint).encode(), kept_work.blob_sha(umbrella_commit[2]).encode(),
        ))
    elif change == "body-edit":
        plan.write_bytes(corrected + b"\nUnaccounted body edit.\n")
    elif change == "other-pin":
        plan.write_bytes(corrected.replace(row_pin(R1).encode(), row_pin("Unrelated").encode()))
        sizing = tmp_path / REPIN_SIZING
        sizing.write_bytes(sizing.read_bytes().replace(R1.encode(), b"Unrelated"))
    else:
        plan.write_bytes(corrected.replace(b"\n", b"\r\n"))
    candidate = plan.read_bytes()
    if change in {"body-edit", "other-pin", "line-endings"}:
        assert candidate != checkpoint
        audit.write_bytes(audit.read_bytes().replace(
            kept_work.blob_sha(corrected).encode(), kept_work.blob_sha(candidate).encode(),
        ))
    index = _git(tmp_path, "ls-files", "--stage", "--", PLAN_REL, UMBRELLA)
    out = _refire(tmp_path, only_rows=["C1"])
    assert plan.read_bytes() == candidate
    _assert_sibling_commit(tmp_path, UMBRELLA, umbrella_commit)
    assert _git(tmp_path, "ls-files", "--stage", "--", PLAN_REL, UMBRELLA) == index
    assert "manifest_handle" not in out, out
    assert out.get("error", "").startswith("kept-hunks-drifted:"), out
    assert f"{PLAN_REL} (recorded {kept_work.blob_sha(checkpoint)})" in out["error"]
    assert UMBRELLA not in out["error"]


ROUTER_FOREIGN_CHECKPOINT = {
    "coordinator_core/install/tests/test_setup_starts_warm_engine.py": "1f37bee165739a82b04cf29e81e3c085f977694c",
    "coordinator_core/ops/workflow_fire/fire.py": "22d5dfbce952cce361a53400654a778500d70008",
    "coordinator_core/warm/hang_restart.py": "3adbef6be51645da8a144ff36e05624e89c14792",
    "docs/plans/2026-11/2026-11-29-hnd-codex-group-em-entry-and-peer-7848f4.md":
        "ac1dccbffd122087c18723fc0d52b8452aa91a94",
    "docs/plans/2026-11/2026-11-30-hnd-checkpoint-reconcile-audited-r-893bd3.md":
        "98660dcf8499a56e3a1439644976fe11a33c607e",
}
ROUTER_OWNED = "scripts/verify_unimatrix_restoration.py"


@pytest.mark.spawns_process
@pytest.mark.parametrize("owned_edit", [False, True], ids=["preserves-foreign", "refuses-owned-edit"])
def test_router_recovery_separates_checkpoint_drift_by_manifest_ownership(tmp_path, owned_edit):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "core.autocrlf", "false")
    _plan(tmp_path)
    write_run_scripts(tmp_path, RUN)
    checkpoint = {**ROUTER_FOREIGN_CHECKPOINT, ROUTER_OWNED: kept_work.blob_sha(b"owned checkpoint\n")}
    paths = tuple(checkpoint)
    for rel in paths:
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"owned checkpoint\n" if rel == ROUTER_OWNED else b"peer staged bytes\r\n")
    _git(tmp_path, "add", "--", *paths)

    record = tmp_path / "state/warp" / KEPT_RUN
    kept_work.write(record, {}, None, post_checkpoint=checkpoint)
    (record / "manifest.json").write_text(
        json.dumps({"rows": [{"id": "C0", "writes": [ROUTER_OWNED]}], "review_declared_paths": [ROUTER_OWNED]}),
        encoding="utf-8",
    )
    assert resume_snapshot.write(tmp_path, RUN, PLAN_REL, [], ["C1"], kept_run=KEPT_RUN)
    for rel in ROUTER_FOREIGN_CHECKPOINT:
        (tmp_path / rel).write_bytes(f"peer live edit in {rel}\r\n".encode())
    if owned_edit:
        (tmp_path / ROUTER_OWNED).write_bytes(b"unexplained owned edit\n")
    live = {rel: (tmp_path / rel).read_bytes() for rel in paths}
    index = _git(tmp_path, "ls-files", "--stage", "--", *paths)
    assert len(index.splitlines()) == len(paths)

    reply = _refire(tmp_path, only_rows=["C1"])
    assert {rel: (tmp_path / rel).read_bytes() for rel in paths} == live
    assert _git(tmp_path, "ls-files", "--stage", "--", *paths) == index
    if owned_edit:
        assert "manifest_handle" not in reply, reply
        error = reply.get("error", "")
        assert error.startswith("kept-hunks-drifted:"), reply
        assert ROUTER_OWNED in error and checkpoint[ROUTER_OWNED] in error
        assert all(rel not in error and blob not in error for rel, blob in ROUTER_FOREIGN_CHECKPOINT.items())
    else:
        assert "manifest_handle" in reply, reply
        manifest = reply_sidecar.read_reply(tmp_path, reply["manifest_handle"])
        assert [row["id"] for row in manifest["rows"]] == ["C1"]
        (chunk,) = _kept_review(_request(tmp_path))
        assert tuple(chunk.paths) == (ROUTER_OWNED,)
        assert set(ROUTER_FOREIGN_CHECKPOINT).isdisjoint(manifest["review_declared_paths"])
    noted = {n["kept_shared_drift"] for n in _notes(tmp_path) if n.get("kept_shared_drift")}
    assert noted == set(ROUTER_FOREIGN_CHECKPOINT)


ROUTER_REVIEW_ONLY = "coordinator_core/ops/dispatch_emit/tests/test_ask_compose_raw_host_gate.py"
LAUNCHER_HOST_GATE_BASELINE = "35fbffee779f8b3ddf7cffed8a1bb83a6d0be5cd"


@pytest.mark.spawns_process
@pytest.mark.parametrize("ownership", ["review-only", "launcher", "widened", "prior-row"])
def test_router_review_inventory_does_not_grant_checkpoint_write_ownership(tmp_path, ownership):
    """Replay the ownership fields relevant to router recovery 51b6e7c5."""
    from coordinator_core.ops.dispatch_emit import in_run_widen

    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "core.autocrlf", "false")
    _plan(tmp_path)
    write_run_scripts(tmp_path, RUN)

    target = tmp_path / ROUTER_REVIEW_ONLY
    target.parent.mkdir(parents=True)
    target.write_bytes(b"checkpoint contents\n")
    checkpoint = kept_work.fingerprint(tmp_path, ROUTER_REVIEW_ONLY)
    _git(tmp_path, "add", "--", ROUTER_REVIEW_ONLY)
    index = _git(tmp_path, "ls-files", "--stage", "--", ROUTER_REVIEW_ONLY)
    assert checkpoint in index

    records = tmp_path / "state/warp"
    kept = records / KEPT_RUN
    kept_work.write(kept, {}, None, post_checkpoint={ROUTER_REVIEW_ONLY: checkpoint})
    router_write = "scripts/verify_unimatrix_restoration.py"
    manifest = {
        "rows": [{"id": "C0", "writes": [router_write]}],
        "write_baseline": {router_write: None},
        "review_declared_paths": [router_write, ROUTER_REVIEW_ONLY],
    }
    if ownership == "launcher":
        manifest["rows"] = [
            {"id": row, "writes": [ROUTER_REVIEW_ONLY]} for row in ("C7", "C3", "C5", "C6")
        ]
        manifest["write_baseline"] = {ROUTER_REVIEW_ONLY: LAUNCHER_HOST_GATE_BASELINE}
    elif ownership == "widened":
        manifest["review_declared_paths"].remove(ROUTER_REVIEW_ONLY)
        in_run_widen.record_widen(kept, "C0", ROUTER_REVIEW_ONLY)
    elif ownership == "prior-row":
        manifest["review_declared_paths"].remove(ROUTER_REVIEW_ONLY)
        prior = records / "previous-launcher-leg"
        prior.mkdir()
        (prior / "manifest.json").write_text(json.dumps({
            "rows": [{"id": "C7", "writes": [ROUTER_REVIEW_ONLY]}],
            "write_baseline": {ROUTER_REVIEW_ONLY: LAUNCHER_HOST_GATE_BASELINE},
            "review_declared_paths": [ROUTER_REVIEW_ONLY],
        }), encoding="utf-8")
        (prior / "run.json").write_text("{}", encoding="utf-8")
        (kept / "run.json").write_text(json.dumps({"resumed_from": prior.name}), encoding="utf-8")
    (kept / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    assert resume_snapshot.write(tmp_path, RUN, PLAN_REL, [], ["C1"], kept_run=KEPT_RUN)

    live = b"live host gate edit\r\n"
    target.write_bytes(live)
    reply = _refire(tmp_path, only_rows=["C1"])

    assert target.read_bytes() == live
    assert _git(tmp_path, "ls-files", "--stage", "--", ROUTER_REVIEW_ONLY) == index
    if ownership == "review-only":
        assert "manifest_handle" in reply, reply
        staged = reply_sidecar.read_reply(tmp_path, reply["manifest_handle"])
        assert [row["id"] for row in staged["rows"]] == ["C1"]
        assert ROUTER_REVIEW_ONLY not in staged["review_declared_paths"]
        assert all(ROUTER_REVIEW_ONLY not in chunk.paths for chunk in _kept_review(_request(tmp_path)))
        (note,) = [note for note in _notes(tmp_path) if note.get("kept_shared_drift") == ROUTER_REVIEW_ONLY]
        assert note["owner_run"] == "unclaimed"
    else:
        assert "manifest_handle" not in reply, reply
        error = reply.get("error", "")
        assert error.startswith("kept-hunks-drifted:"), reply
        assert f"{ROUTER_REVIEW_ONLY} (recorded {checkpoint})" in error
        assert all(note.get("kept_shared_drift") != ROUTER_REVIEW_ONLY for note in _notes(tmp_path))
