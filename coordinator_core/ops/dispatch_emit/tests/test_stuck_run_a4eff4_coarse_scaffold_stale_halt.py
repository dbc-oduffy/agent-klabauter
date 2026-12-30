"""A run's exact recorded blob of a coarse file is its own; a refused attribution names file, hunks and owner or says
the evidence is missing; a blank review scaffold owes nothing; a later halt reason replaces a stale one."""

from __future__ import annotations

import json
import subprocess
import time

import pytest

from coordinator_core.ops.dispatch_emit import own_hunk_candidate as ohc
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

PATH = "tests/big.py"
RUN = "warp-2026-12-17-x-aaaaaa-20261217T052903-a4eff4"
#: Stamped now: a one-line match from a peer older than `ohc.LONE_LINE_PEER_AGE_S` is coincidence, not ownership.
PEER = time.strftime("warp-%Y-%m-%d-y-bbbbbb-%Y%m%dT%H%M%S-f3e1de", time.gmtime())


def _body(middle: str = "m", extra: str = "") -> bytes:
    rows = [f"head_{i} = {i}" for i in range(600)] + [f"{middle}_{i} = {i}" for i in range(300)]
    rows += [extra] if extra else []
    rows += [f"tail_{i} = {i}" for i in range(600)]
    return ("\n".join(rows) + "\n").encode()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    from coordinator_core.win_portability import no_console_creationflags

    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)

    def git(*args, data=None):
        return git_setup.run(["git", *args], cwd=str(root), input=data, capture_output=True, check=True,
                              **no_console_creationflags()).stdout.decode().strip()

    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    git("config", "core.autocrlf", "false")
    (root / PATH).write_bytes(_body())
    git("add", ".")
    git("commit", "-q", "-m", "seed")
    return root, git


def _record(root, git, run_id, data, kind="kept"):
    sha = git("hash-object", "-w", "--stdin", data=data)
    rdir = root / RECORD_DIR_ROOT / run_id
    rdir.mkdir(parents=True, exist_ok=True)
    if kind == "kept":
        (rdir / "kept.json").write_text(json.dumps({"chunks": {"C1": {"paths": {PATH: sha}}}}), encoding="utf-8")
    else:
        (rdir / "write_prints.json").write_text(json.dumps({PATH: sha}), encoding="utf-8")
    return rdir


@pytest.mark.spawns_process
def test_the_runs_exact_blob_of_a_coarse_file_is_its_own_whole(repo):
    root, git = repo
    tree = _body("own")
    _record(root, git, RUN, tree)
    res = ohc.candidate(root, RUN, PATH, _body(), tree, declared=True)
    assert res["bytes"] == tree and res["excluded"] == []


@pytest.mark.spawns_process
def test_a_peer_that_printed_the_same_bytes_ties_and_is_named_ambiguous(repo):
    root, git = repo
    tree = _body("own")
    _stage(root, git, RUN, "S1")
    _stage(root, git, PEER, "S1")
    _record(root, git, RUN, tree)
    _record(root, git, PEER, tree, kind="print")
    res = ohc.candidate(root, RUN, PATH, _body(), tree, declared=True)
    assert res["bytes"] == tree and res["excluded"] == []
    assert res["ambiguous"] == [{"lines": "all", "owner": PEER}]


@pytest.mark.spawns_process
def test_the_ask_this_run_superseded_is_not_named_a_tie(repo):
    root, git = repo
    tree = _body("own")
    run_dir = _stage(root, git, RUN, "S1")
    parent_dir = _stage(root, git, PEER, "S1")
    (run_dir / "run.json").write_text(json.dumps({"chain_parent": PEER}), encoding="utf-8")
    (parent_dir / "halted.json").write_text(
        json.dumps({
            "status": "superseded", "superseded_by": RUN,
            "superseded_evidence": {"kind": "superseded-by-successor", "successor": RUN},
        }),
        encoding="utf-8",
    )
    _record(root, git, RUN, tree)
    _record(root, git, PEER, tree, kind="print")
    res = ohc.candidate(root, RUN, PATH, _body(), tree, declared=True)
    assert res["bytes"] == tree and "ambiguous" not in res


@pytest.mark.spawns_process
def test_a_baseline_the_chained_ask_wrote_is_the_runs_own_two_attempts_later(repo):
    root, git = repo
    tree = _body("own")
    first = "warp-2026-12-16-y-bbbbbb-20261216T133300-c27c3e"
    run_dir = _stage(root, git, RUN, "S2", pre_blob=tree)
    (run_dir / "run.json").write_text(json.dumps({"resumed_from": first, "predecessor": first}), encoding="utf-8")
    first_dir = _stage(root, git, first, "S2")
    (first_dir / "run.json").write_text(json.dumps({"chain_parent": PEER}), encoding="utf-8")
    ask_dir = _stage(root, git, PEER, "S1")
    _record(root, git, RUN, tree)
    _record(root, git, PEER, tree, kind="print")
    assert ohc.candidate(root, RUN, PATH, _body(), tree, declared=True)["refused"] == ohc.PRE_STAGE_DIRT
    (ask_dir / "halted.json").write_text(
        json.dumps({
            "status": "superseded", "superseded_by": first,
            "superseded_evidence": {"kind": "superseded-by-successor", "successor": first},
        }),
        encoding="utf-8",
    )
    res = ohc.candidate(root, RUN, PATH, _body(), tree, declared=True)
    assert res == {"bytes": tree, "excluded": []}


@pytest.mark.spawns_process
def test_a_peer_blob_that_differs_from_the_tree_is_never_landed_as_ours(repo):
    root, git = repo
    tree = _body("own")
    _record(root, git, RUN, tree)
    _record(root, git, PEER, _body("theirs"), kind="print")
    res = ohc.candidate(root, RUN, PATH, _body(), tree, declared=True)
    assert res["bytes"] == tree and "ambiguous" not in res  # a peer blob sharing no added line is no claim on the tree


@pytest.mark.spawns_process
def test_a_peer_blob_sharing_an_unexplained_added_line_is_never_landed_as_ours(repo):
    root, git = repo
    tree = _body("own", extra="shared_helper_definition = 42")
    _record(root, git, RUN, tree)
    _record(root, git, PEER, _body("theirs", extra="shared_helper_definition = 42"), kind="print")
    res = ohc.candidate(root, RUN, PATH, _body(), tree, declared=True)
    assert "bytes" not in res and res["refused"] == ohc.COARSE and res["owner"] == PEER and res["peers"] == {PEER: 1}


@pytest.mark.spawns_process
def test_a_shared_line_an_earlier_blob_of_the_run_already_holds_is_the_runs_own(repo):
    root, git = repo
    early = _body("early", extra="shared_helper_definition = 42")
    tree = _body("own", extra="shared_helper_definition = 42")
    rdir = _record(root, git, RUN, early)
    sha = git("hash-object", "-w", "--stdin", data=tree)
    (rdir / "write_prints.json").write_text(json.dumps({PATH: sha}), encoding="utf-8")
    _record(root, git, PEER, _body("theirs", extra="shared_helper_definition = 42"), kind="print")
    res = ohc.candidate(root, RUN, PATH, _body(), tree, declared=True)
    assert res["bytes"] == tree


@pytest.mark.spawns_process
def test_a_refusal_names_the_owner_or_says_the_evidence_is_missing_and_the_next_call(repo):
    from coordinator_core.ops import review_prep

    root, git = repo
    tree = _body("own")
    (root / PATH).write_bytes(tree)
    _record(root, git, RUN, _body("elsewhere"))
    missing = review_prep._own_hunk_views(root, RUN, [PATH])[PATH]
    assert missing.named == (("refused", ""),)
    assert "evidence missing" in missing.why and "next:" in missing.why and "dispatch.resume_paused" not in missing.why
    assert "re-run the chunk" in missing.why
    marker = root / RECORD_DIR_ROOT / RUN / "halted.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("{}", encoding="utf-8")
    assert "dispatch.resume_paused" in review_prep._own_hunk_views(root, RUN, [PATH])[PATH].why
    marker.unlink()

    tree = _body("own", extra="shared_helper_definition = 42")
    (root / PATH).write_bytes(tree)
    _record(root, git, RUN, tree)
    _record(root, git, PEER, _body("theirs", extra="shared_helper_definition = 42"), kind="print")
    named = review_prep._own_hunk_views(root, RUN, [PATH])[PATH]
    assert named.named == (("refused", PEER),)
    assert PEER in named.why and "next:" in named.why


_SCAFFOLD = """---
status: open
agent_type: game-dev:staff-game-dev
---

## Verdict

## Findings

<!-- One entry per finding: `- [severity] <finding>` -->

## Exit interview

- What did you have to work out?
"""


def _inline(rel):
    return {"wave_reviews": [{"agent_type": "game-dev:staff-game-dev", "verdict": "REQUIRES_CHANGES", "sidecar_path": rel}],
            "wave_sidecar_paths": [rel]}


def test_an_unfilled_scaffold_is_no_verdict_and_never_a_finding(tmp_path):
    from coordinator_core.ops.dispatch_emit import terminal_commit_review as tcr

    (tmp_path / "s.md").write_text(_SCAFFOLD, encoding="utf-8")
    assert tcr._unverifiable_standing(tmp_path, _inline("s.md")) == []
    assert tcr.review_owed_findings(tmp_path, _inline("s.md")) is None


def test_a_filled_findings_section_still_owes(tmp_path):
    from coordinator_core.ops.dispatch_emit import terminal_commit_review as tcr

    (tmp_path / "s.md").write_text(_SCAFFOLD.replace("-->", "-->\n- [high] the cap is unchecked"), encoding="utf-8")
    assert tcr._unverifiable_standing(tmp_path, _inline("s.md")) == ["s.md:no-ledger-rows"]


def test_a_later_halt_reason_replaces_a_stale_one_and_keeps_the_earlier_in_history(tmp_path):
    from coordinator_core.ops.dispatch_emit import halted_run

    rd = tmp_path / RECORD_DIR_ROOT / RUN
    rd.mkdir(parents=True)
    halted_run.write_halt_marker(rd, halted="review_blocked", sizing_rel="state/sizings/x.yaml", reason="first")
    halted_run.write_halt_marker(rd, halted="commit", sizing_rel="state/sizings/x.yaml", reason="later")
    marker = json.loads((rd / halted_run.HALTED_FILE).read_text(encoding="utf-8"))
    assert "later" in marker["reason"] and "first" not in marker["reason"]
    assert marker["history"]


def _stage(root, git, run_id, session, pre_blob=None):
    rdir = root / RECORD_DIR_ROOT / run_id
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "run-stage.json").write_text(json.dumps({"session_id": session, "submitter_session_id": session}), encoding="utf-8")
    if pre_blob is not None:
        sha = git("hash-object", "-w", "--stdin", data=pre_blob)
        (rdir / "stage-dirt.json").write_text(json.dumps({"pre_stage": {PATH: sha}}), encoding="utf-8")
    return rdir


@pytest.mark.spawns_process
def test_an_unrecorded_pre_stage_line_even_a_short_one_refuses_with_its_count(repo):
    root, git = repo
    pre = _body("own", extra="x = 1")
    tree = _body("own", extra="x = 1") + b"y = 2\n"
    _stage(root, git, RUN, "S1", pre_blob=pre)
    _record(root, git, RUN, tree)
    res = ohc.candidate(root, RUN, PATH, _body(), tree, declared=True)
    assert "bytes" not in res and res["refused"] == ohc.PRE_STAGE_DIRT and res["unexplained"] > 0
    from coordinator_core.ops import review_prep

    assert "line(s) already dirty before the run staged" in review_prep._refusal_why(RUN, res, "") and "next:" in review_prep._refusal_why(RUN, res, "")


@pytest.mark.spawns_process
def test_pre_stage_lines_a_same_session_run_recorded_are_explained(repo):
    root, git = repo
    pre = _body("own", extra="x = 1")
    tree = pre + b"y = 2\n"
    _stage(root, git, RUN, "S1", pre_blob=pre)
    _record(root, git, RUN, tree)
    _stage(root, git, PEER, "S1")
    _record(root, git, PEER, pre, kind="print")
    res = ohc.candidate(root, RUN, PATH, _body(), tree, declared=True)
    assert res["bytes"] == tree


@pytest.mark.spawns_process
@pytest.mark.parametrize("peer_em, accepted", [("EM1", True), ("EM2", False)])
def test_pre_stage_bytes_a_sibling_ask_of_the_same_em_withheld_are_explained(repo, peer_em, accepted):
    """example-retrieval-repo b505b8 over 804267, 2026-12-17: sibling asks, distinct driver sessions, the older run released."""
    root, git = repo
    pre = _body("own", extra="x = 1")
    tree = pre + b"y = 2\n"
    run_dir = _stage(root, git, RUN, "driver-1", pre_blob=pre)
    _record(root, git, RUN, tree)
    peer_dir = _stage(root, git, PEER, "driver-2")
    sha = git("hash-object", "-w", "--stdin", data=pre)
    (peer_dir / "withheld-own-delta.json").write_text(json.dumps({"paths": {PATH: {"blob": sha, "base": sha}}}), encoding="utf-8")
    for rdir, ask, em in ((run_dir, "ask-20260101T000000-aaaaa1", "EM1"), (peer_dir, "ask-20260101T000000-aaaaa2", peer_em)):
        _stage(root, git, ask, em)
        (rdir / "run.json").write_text(json.dumps({"chain_parent": ask}), encoding="utf-8")
    res = ohc.candidate(root, RUN, PATH, _body(), tree, declared=True)
    assert (res.get("bytes") == tree) is accepted, res


@pytest.mark.spawns_process
def test_a_pre_stage_line_only_another_session_recorded_refuses(repo):
    root, git = repo
    pre = _body("own", extra="x = 1")
    tree = pre + b"y = 2\n"
    _stage(root, git, RUN, "S1", pre_blob=pre)
    _record(root, git, RUN, tree)
    _stage(root, git, PEER, "S2")
    _record(root, git, PEER, pre, kind="print")
    res = ohc.candidate(root, RUN, PATH, _body(), tree, declared=True)
    assert "bytes" not in res and res["refused"] in (ohc.PRE_STAGE_DIRT, ohc.COARSE)


@pytest.mark.spawns_process
def test_another_session_peer_adding_a_distinctive_unexplained_line_is_named_live_or_not(repo):
    """A lone short line (`z = 1`) is coincidence since b6681d (`_real_matches`); a distinctive one names its peer."""
    root, git = repo
    line = "zeta_marker = compute_frame(1)"
    tree = _body("own", extra=line)
    _stage(root, git, RUN, "S1")
    _record(root, git, RUN, tree)
    _stage(root, git, PEER, "S2")
    _record(root, git, PEER, _body("theirs", extra=line), kind="print")
    res = ohc.candidate(root, RUN, PATH, _body(), tree, declared=True)
    assert "bytes" not in res and res["owner"] == PEER and res["peers"] == {PEER: 1}
    from coordinator_core.ops import review_prep

    assert "counts" not in review_prep._refusal_why(RUN, res, PEER) and PEER in str(res["peers"])


def test_a_path_inside_one_runs_own_record_dir_is_never_ambiguous(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import run_token

    records = [{"run_id": r, "session_id": "S1"} for r in (A_RUN, B_RUN)]
    monkeypatch.setattr(run_token, "live_records", lambda root: iter(records))
    rel = f"{RECORD_DIR_ROOT}/{A_RUN}/pre-planning/game-dev/corpus-basis.md"
    for run in (A_RUN, B_RUN):
        run_write_prints.bind_leg(tmp_path, run, "agentX")
    assert run_write_prints.resolve_run(tmp_path, "S1", "agentX", rel) == A_RUN
    assert run_write_prints.resolve_run(tmp_path, "S1", "agentY", "free.txt") is None


A_RUN, B_RUN = "ask-20261217T162306-5fb690", "warp-2026-12-17-n-5fb690-20261217T163016-b13cb3"
from coordinator_core.ops.dispatch_emit import run_write_prints  # noqa: E402


def _edited_ends(text: bytes) -> bytes:
    return text.replace(b"head_5 = 5", b"head_5 = 'EDIT-A'").replace(b"tail_590 = 590", b"tail_590 = 'EDIT-B'")


@pytest.mark.spawns_process
def test_a_crlf_eol_lf_file_with_two_separated_edits_splits_into_two_hunks(repo):
    from coordinator_core.ops.dispatch_emit import kept_work, run_hunk_claims as rhc

    root, git = repo
    (root / ".gitattributes").write_bytes(b"*.py text eol=lf\n")
    git("add", ".gitattributes")
    git("commit", "-q", "-m", "attrs")
    head = _body()
    work = _edited_ends(head).replace(b"\n", b"\r\n")
    (root / PATH).write_bytes(work)
    tree = kept_work.checkin_form(root, PATH, work)
    assert tree == _edited_ends(head)
    assert rhc.exceeds_match_bound(ohc._key(head), ohc._key(tree))

    first = git("hash-object", "-w", "--stdin", data=head.replace(b"head_5 = 5", b"head_5 = 'EDIT-A'"))
    second = git("hash-object", "-w", "--stdin", data=head.replace(b"tail_590 = 590", b"tail_590 = 'EDIT-B'"))
    rdir = root / RECORD_DIR_ROOT / RUN
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "kept.json").write_text(
        json.dumps({"chunks": {"C1": {"paths": {PATH: first}}, "C2": {"paths": {PATH: second}}}}), encoding="utf-8"
    )

    res = ohc.candidate(root, RUN, PATH, head, tree, declared=True)

    assert res["bytes"] == tree and res["excluded"] == []
    assert len(rhc.anchored_opcodes(ohc._key(head), ohc._key(tree))[0]) >= 4
