"""A declared path a row's own CLI wrote (over the Write output cap) lands through
``dispatch.terminal_commit`` once the row claims it with ``dispatch.claim_cli_write``."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.git.content_hash import eol_folded_sha256
from coordinator_core.ops.dispatch_emit import (
    cli_write_claim, halted_run, own_edit_journal, run_write_prints, terminal_commit, write_baseline, write_proof,
)
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.refire_own_delta_union import own_delta_union
from coordinator_core.ops.dispatch_emit.tests._git_fixture import journaled_write
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.session import core as session_core
from coordinator_core.session import scope as session_scope
from coordinator_core.session import touch_record
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SELF = "5e1f0000-0000-4000-8000-0000000000c1"
AGENT = "a1b2c3d4e5f60718"
RUN = "warp-2026-12-02-cli-claim-aaaaaa-20261202T000000-bbbbbb"
ROW = "C2"
DECLARED = "data/index.json"
CLI_SCRIPT = (
    "import json, sys; "
    "json.dump({'rows': [{'id': i, 'v': 'x' * 40} for i in range(3000)]}, open(sys.argv[1], 'w'), indent=1)"
)


def _git(args, cwd: Path) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    ).stdout


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    (root / "data").mkdir()
    (root / DECLARED).write_text('{"rows": []}\n', encoding="utf-8", newline="")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "seed"], root)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", SELF)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    session_core.init(SELF, cwd=str(root))
    hub = Path(session_core.sessions_dir(str(root)))
    (hub / SELF / "dispatched-agents.txt").write_text(
        f"{AGENT}\tt\tcoordinator:executor\t{time.time() - 600}\n", encoding="utf-8", newline=""
    )
    (hub / ".agents" / AGENT).mkdir(parents=True)
    (hub / ".agents" / AGENT / "em-session-id.txt").write_text(SELF + "\n", encoding="utf-8", newline="")
    record = root / "scratch" / "warp" / RUN
    record.mkdir(parents=True)
    (record / "manifest.json").write_text(
        json.dumps({
            "rows": [{"id": ROW, "writes": [DECLARED]}],
            "write_baseline": write_baseline.capture(root, [DECLARED]),
        }), encoding="utf-8", newline=""
    )
    (record / "run-stage.json").write_text(
        json.dumps({"started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 300))}),
        encoding="utf-8", newline="",
    )
    (record / "run.json").write_text("{}", encoding="utf-8", newline="")
    (record / "submission.json").write_text(
        json.dumps({"submitted_at": time.time() - 300}), encoding="utf-8", newline=""
    )
    return root


def _run_cli(repo: Path) -> bytes:
    subprocess.run(
        [sys.executable, "-c", CLI_SCRIPT, str(repo / DECLARED)], check=True, **no_console_creationflags()
    )
    data = (repo / DECLARED).read_bytes()
    assert len(data) > 100_000
    return data


def _land(repo: Path) -> dict:
    request = CommitRequest(chunks=(ChunkCommit(id=ROW, title="t", paths=(DECLARED,)),))
    (repo / "run.mjs").write_text("// emitted\n" + render_marker(request) + "\n", encoding="utf-8", newline="")
    return terminal_commit._handler(
        {
            "script_path": "run.mjs", "incomplete_chunks": [], "inline_review": reviewed(),
            "session_id": SELF, "run_id": RUN,
        },
        repo_root=repo / ".git",
    )


def _earlier_recorded_write(repo: Path) -> str:
    """The executor's Write of an earlier version: a hashed session event older than the CLI's output."""
    stub = repo / DECLARED
    stub.write_text('{"rows": [1]}\n', encoding="utf-8", newline="")
    digest = touch_record.compute_content_hash(stub)
    hub = Path(session_core.sessions_dir(str(repo)))
    touch_record.append_event(
        touch_record.sink_path(hub / SELF), session_id=SELF, agent_id=None, verb=touch_record.VERB_TOUCH,
        path=DECLARED, content_hash=digest, kind=touch_record.KIND_WRITE, timestamp=time.time() - 100,
    )
    return digest


def _claim(repo: Path) -> dict:
    return cli_write_claim._handler(
        {"run_id": RUN, "row_id": ROW, "path": DECLARED, "cli": f"python -c {CLI_SCRIPT!r}", "agent_id": AGENT},
        repo_root=repo / ".git",
    )


def _head_bytes(repo: Path) -> bytes:
    return subprocess.run(
        ["git", "show", f"HEAD:{DECLARED}"], cwd=str(repo), capture_output=True, check=True,
        **no_console_creationflags(),
    ).stdout


def _refused_with_accept_call(out: dict) -> None:
    assert out.get("committed") is not True, out
    assert out.get("refused") == write_proof.NO_RECORD_OF_A_WRITE, out
    assert out["unlanded_paths"] == [DECLARED], out
    assert "accept_blobs" in out["error"], out


def _manifest(repo: Path, change) -> None:
    path = repo / "scratch" / "warp" / RUN / "manifest.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    change(doc)
    path.write_text(json.dumps(doc), encoding="utf-8", newline="")


def test_a_cli_write_over_a_recorded_write_is_not_committed_without_the_claim(repo):
    _earlier_recorded_write(repo)
    _run_cli(repo)
    out = _land(repo)
    assert out.get("committed") is not True, out
    _refused_with_accept_call(out)
    assert _head_bytes(repo) == b'{"rows": []}\n'


def test_a_claimed_cli_write_lands_at_the_recorded_sha(repo):
    _earlier_recorded_write(repo)
    data = _run_cli(repo)
    claim = _claim(repo)
    assert claim["ok"] is True, claim
    assert claim["sha256"] == eol_folded_sha256(data)
    out = _land(repo)
    assert out["committed"] is True, out
    assert out["landed_by_claim"] == [DECLARED], out
    assert eol_folded_sha256(_head_bytes(repo)) == eol_folded_sha256(data)
    recorded = json.loads((repo / "scratch" / "warp" / RUN / "cli_writes.json").read_text(encoding="utf-8"))
    assert [(e["row"], e["path"], e["sha256"]) for e in recorded] == [(ROW, DECLARED, claim["sha256"])]


def test_a_claim_of_a_path_the_row_never_declared_is_refused_and_the_cli_write_stays_uncommitted(repo):
    _earlier_recorded_write(repo)
    _run_cli(repo)
    refused = cli_write_claim._handler(
        {"run_id": RUN, "row_id": ROW, "path": "data/other.json", "cli": "x", "agent_id": AGENT},
        repo_root=repo / ".git",
    )
    assert refused["ok"] is False and DECLARED in refused["error"]
    assert _land(repo).get("committed") is not True


def test_bytes_that_differ_from_the_claim_are_refused(repo):
    _run_cli(repo)
    assert _claim(repo)["ok"] is True
    with open(repo / DECLARED, "ab") as stream:
        stream.write(b"\ntyped after the claim\n")

    _refused_with_accept_call(_land(repo))
    assert _head_bytes(repo) == b'{"rows": []}\n'


def test_a_claim_on_a_file_dirty_at_stage_is_refused(repo):
    (repo / DECLARED).write_text('{"rows": ["typed before the stage"]}\n', encoding="utf-8", newline="")
    _manifest(repo, lambda doc: doc.update(write_baseline=write_baseline.capture(repo, [DECLARED])))
    _run_cli(repo)
    assert _claim(repo)["ok"] is True

    _refused_with_accept_call(_land(repo))
    assert _head_bytes(repo) == b'{"rows": []}\n'


@pytest.mark.parametrize("drop", [DECLARED, "write_baseline"])
def test_a_claim_with_no_write_baseline_is_refused(repo, drop):
    _manifest(repo, lambda doc: (doc["write_baseline"] if drop == DECLARED else doc).pop(drop))
    _run_cli(repo)
    assert _claim(repo)["ok"] is True
    union = own_delta_union(repo, RUN)

    assert write_proof.unproven(repo, RUN, [DECLARED], union, whole=True) == {DECLARED}
    assert "accept_blobs" in write_proof.remedy(repo, RUN, [DECLARED], union, whole_route=True)
    assert _land(repo).get("committed") is not True
    assert _head_bytes(repo) == b'{"rows": []}\n'


def test_a_claim_over_a_line_a_peer_run_wrote_is_no_proof(repo):
    data = _run_cli(repo)
    assert _claim(repo)["ok"] is True
    claimed: set = set()
    union = own_delta_union(repo, RUN)
    assert write_proof.unproven(repo, RUN, [DECLARED], union, whole=True, by_claim=claimed) == set()
    assert claimed == {DECLARED}

    peer = f"ask-{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-5b11d0"
    home = repo / "state" / "warp" / peer
    home.mkdir(parents=True)
    (home / "manifest.json").write_text(
        json.dumps({"rows": [{"id": "C1", "writes": [DECLARED]}], "doc_writes": []}), encoding="utf-8"
    )
    halted_run.write_halt_marker(home, halted="test-halt", sizing_rel=None)
    marker = json.loads((home / halted_run.HALTED_FILE).read_text(encoding="utf-8"))
    marker[halted_run.HALT_RUN_ARTIFACTS_FIELD] = {"withheld": {DECLARED: ""}}
    (home / halted_run.HALTED_FILE).write_text(json.dumps(marker), encoding="utf-8")
    line = data.replace(b"\r\n", b"\n").decode().splitlines(True)[3]
    own_edit_journal.append(home, DECLARED, "edit", "", line)

    claimed.clear()
    assert write_proof.unproven(repo, RUN, [DECLARED], union, whole=True, by_claim=claimed) == {DECLARED}
    assert claimed == set()
    assert peer in write_proof.remedy(repo, RUN, [DECLARED], union, whole_route=True)


def _session_write(repo: Path, session: str, *, agent=None, ago: float = 0.0) -> None:
    hub = Path(session_core.sessions_dir(str(repo)))
    home = hub / ".agents" / agent if agent else hub / session
    home.mkdir(parents=True, exist_ok=True)
    if agent:
        (home / "em-session-id.txt").write_text(session + "\n", encoding="utf-8", newline="")
    touch_record.append_event(
        touch_record.sink_path(home), session_id=session, agent_id=agent, verb=touch_record.VERB_TOUCH, path=DECLARED,
        content_hash="0" * 64, kind=touch_record.KIND_WRITE, timestamp=time.time() - ago,
    )


@pytest.mark.parametrize("agent", [None, "c9c9c9c9c9c9c9c9"])
def test_a_claim_that_keeps_an_ended_sessions_recorded_line_is_refused(repo, agent):
    other = "5e1f0000-0000-4000-8000-0000000000c9"
    (repo / DECLARED).write_text('{"rows": ["written by the other session"]}\n', encoding="utf-8", newline="")
    _session_write(repo, other, agent=agent, ago=60)
    with open(repo / DECLARED, "ab") as stream:
        stream.write(b'{"rows": ["added by the row\'s CLI"]}\n')
    assert _claim(repo)["ok"] is True

    assert _unproven(repo) == {DECLARED}
    out = _land(repo)
    if agent:
        _refused_with_accept_call(out)
    else:
        # the peer-claim check answers first for a session whose record is not archived.
        assert out["committed"] is False and out["refused"] == "peer-claim", out
    assert _head_bytes(repo) == b'{"rows": []}\n'


def _lines_kept_by_the_cli(repo: Path) -> None:
    (repo / DECLARED).write_text('{"rows": ["written by someone else", "added by the row\'s CLI"]}\n', encoding="utf-8", newline="")
    assert _claim(repo)["ok"] is True


OTHER = "5e1f0000-0000-4000-8000-0000000000c9"


def test_a_claim_that_keeps_an_archived_sessions_line_is_refused(repo):
    _session_write(repo, OTHER, ago=60)
    assert session_scope.archive(OTHER, cwd=str(repo)) is True
    hub = Path(session_core.sessions_dir(str(repo)))
    assert not (hub / OTHER).exists() and list((hub / ".archive").glob(f"{OTHER}-*"))
    _lines_kept_by_the_cli(repo)

    _refused_with_accept_call(_land(repo))


def test_a_line_of_a_session_archived_twice_in_one_day_is_seen(repo):
    hub = Path(session_core.sessions_dir(str(repo)))
    (hub / OTHER).mkdir(parents=True)
    (hub / OTHER / "left-behind.txt").write_text("first\n", encoding="utf-8")
    assert session_scope.archive(OTHER, cwd=str(repo)) is True
    _session_write(repo, OTHER, ago=60)
    assert session_scope.archive(OTHER, cwd=str(repo)) is True
    assert list((hub / ".archive").glob(f"{OTHER}-*/{OTHER}/{touch_record.RECORD_FILENAME}"))
    _lines_kept_by_the_cli(repo)

    _refused_with_accept_call(_land(repo))


def test_an_unreadable_fire_record_refuses_the_claim(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import land_run

    def unreadable(_root, _run_id):
        raise RuntimeError("made up")

    _run_cli(repo)
    assert _claim(repo)["ok"] is True
    monkeypatch.setattr(land_run, "_fired_driver_sessions", unreadable)

    assert write_proof.unproven(repo, RUN, [DECLARED], own_delta_union(repo, RUN), whole=True) == {DECLARED}


def test_a_claim_that_keeps_an_archived_agents_line_is_refused(repo, monkeypatch):
    agent = "c9c9c9c9c9c9c9c9"
    _session_write(repo, OTHER, agent=agent, ago=60)
    hub = Path(session_core.sessions_dir(str(repo)))
    (hub / OTHER).mkdir(parents=True, exist_ok=True)
    (hub / OTHER / "dispatched-agents.txt").write_text(f"{agent}\tt\tx\t{time.time() - 90}\n", encoding="utf-8", newline="")
    monkeypatch.setattr(session_scope, "_AGENT_DROP_RECENCY_SECONDS", -1)
    assert session_scope.archive(OTHER, cwd=str(repo)) is True
    assert not (hub / ".agents" / agent).exists() and list((hub / ".archive").glob(f"_agents-{agent}-*"))
    _lines_kept_by_the_cli(repo)

    _refused_with_accept_call(_land(repo))


@pytest.mark.parametrize("bound", [False, True])
def test_only_this_runs_agents_of_the_same_session_are_its_own(repo, bound):
    sibling = "d7d7d7d7d7d7d7d7"
    _session_write(repo, SELF, agent=sibling, ago=60)
    if bound:
        assert run_write_prints.bind_leg(repo, RUN, sibling) is True
    _lines_kept_by_the_cli(repo)

    out = _land(repo)

    if bound:
        assert out["committed"] is True and out["landed_by_claim"] == [DECLARED], out
    else:
        _refused_with_accept_call(out)


def _resumed_from_an_earlier_run(repo: Path, *, baselined: bool) -> Path:
    first = "warp-2026-12-02-cli-claim-aaaaaa-20261201T230000-cccccc"
    home, earlier = (repo / "scratch" / "warp" / run for run in (RUN, first))
    earlier.mkdir(parents=True)
    manifest = json.loads((home / "manifest.json").read_text(encoding="utf-8"))
    if not baselined:
        manifest = {"rows": [], "write_baseline": {}}
    (earlier / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    stage = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 7200))
    (earlier / "run-stage.json").write_text(json.dumps({"started_at": stage}), encoding="utf-8")
    (earlier / "run.json").write_text("{}", encoding="utf-8")
    (home / "run.json").write_text(json.dumps({"resumed_from": first}), encoding="utf-8")
    return earlier


def _unproven(repo: Path) -> set:
    return write_proof.unproven(repo, RUN, [DECLARED], own_delta_union(repo, RUN), whole=True)


@pytest.mark.parametrize("baselined", [True, False])
def test_a_write_since_the_chains_first_stage_refuses_a_refires_claim(repo, baselined):
    earlier = _resumed_from_an_earlier_run(repo, baselined=baselined)
    assert not (earlier / cli_write_claim.CLI_WRITES_FILE).exists()
    _session_write(repo, OTHER, ago=3600)
    _lines_kept_by_the_cli(repo)

    assert _unproven(repo) == {DECLARED}


def test_a_refires_claim_holds_when_nobody_else_wrote(repo):
    _resumed_from_an_earlier_run(repo, baselined=True)
    _run_cli(repo)
    assert _claim(repo)["ok"] is True

    assert _unproven(repo) == set()


@pytest.mark.parametrize("name", ["manifest.json", "run.json", "run-stage.json"])
def test_an_unreadable_record_of_an_earlier_stage_refuses_the_claim(repo, name):
    earlier = _resumed_from_an_earlier_run(repo, baselined=True)
    _run_cli(repo)
    assert _claim(repo)["ok"] is True
    (earlier / name).write_text("{", encoding="utf-8")

    assert _unproven(repo) == {DECLARED}


def test_a_chain_that_never_reaches_a_first_run_refuses_the_claim(repo):
    earlier = _resumed_from_an_earlier_run(repo, baselined=True)
    _run_cli(repo)
    assert _claim(repo)["ok"] is True
    (earlier / "run.json").write_text(json.dumps({"resumed_from": RUN}), encoding="utf-8")

    assert _unproven(repo) == {DECLARED}


def test_an_unreadable_run_record_refuses_the_claim(repo):
    _run_cli(repo)
    assert _claim(repo)["ok"] is True
    (repo / "scratch" / "warp" / RUN / "run.json").write_text("{", encoding="utf-8")

    assert _unproven(repo) == {DECLARED}


def test_a_line_the_runs_own_session_typed_does_not_break_a_claim(repo):
    _session_write(repo, SELF, ago=60)
    _lines_kept_by_the_cli(repo)

    out = _land(repo)

    assert out["committed"] is True and out["landed_by_claim"] == [DECLARED], out


def test_a_record_that_vanishes_during_the_read_refuses_the_claim(repo, monkeypatch):
    _run_cli(repo)
    assert _claim(repo)["ok"] is True
    real = open

    def gone(file, *args, **kwargs):
        if str(file).endswith(touch_record.RECORD_FILENAME):
            raise FileNotFoundError(file)
        return real(file, *args, **kwargs)

    monkeypatch.setattr(cli_write_claim, "open", gone, raising=False)

    assert write_proof.unproven(repo, RUN, [DECLARED], own_delta_union(repo, RUN), whole=True) == {DECLARED}


def test_a_stage_older_than_the_claim_window_refuses_the_claim(repo):
    _run_cli(repo)
    assert _claim(repo)["ok"] is True
    old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - cli_write_claim.CLAIM_WINDOW_SECS - 60))
    (repo / "scratch" / "warp" / RUN / "run-stage.json").write_text(json.dumps({"started_at": old}), encoding="utf-8")

    _refused_with_accept_call(_land(repo))


def test_another_sessions_write_before_the_stage_does_not_break_a_claim(repo):
    _session_write(repo, OTHER, ago=3600)
    assert session_scope.archive(OTHER, cwd=str(repo)) is True
    _run_cli(repo)
    assert _claim(repo)["ok"] is True

    out = _land(repo)

    assert out["committed"] is True, out
    assert out["landed_by_claim"] == [DECLARED], out


def test_a_claim_over_the_runs_own_journaled_edit_images_the_whole_file(repo):
    journaled_write(repo, RUN, DECLARED, '{"rows": [1]}\n')
    data = _run_cli(repo)
    assert _claim(repo)["ok"] is True

    assert own_delta_union(repo, RUN).paths[DECLARED].image == data.replace(b"\r\n", b"\n")
