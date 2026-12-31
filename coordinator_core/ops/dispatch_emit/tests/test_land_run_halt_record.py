"""land_run halted mode: one commit of the record dir and the finished chunks' product."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops.ceremony import commit_v2
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import halted_run, land_run_halt, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

# Minted now: a halted run older than halted_hold_release.STALE_HOLD_BOUND_SECONDS holds nothing, so a fixed
# date would turn the held_paths assertions red once the calendar passes it.
_MINT = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
RUN = f"ask-{_MINT}-aaaaaa"
PEER_RUN = f"ask-{_MINT}-bbbbbb"
LEDGER = {"halted": "ledger-check", "reason": "row R1 open"}
PASSING = {"targeted_tests": {"status": "pass", "tests_failed": 0, "baseline": None}}


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(root), check=True, capture_output=True, text=True, **no_console_creationflags()
    ).stdout


def _write(root: Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@t.example")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "core.autocrlf", "false")
    _write(tmp_path, "docs/plans/peer.md", "peer\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "seed")
    return tmp_path


@pytest.fixture
def frozen_marker_head(monkeypatch):
    """The halt marker stamps HEAD, which a landing moves: freeze that one read so a repeat landing can find nothing new."""
    from types import SimpleNamespace

    from coordinator_core.git import git_state
    from coordinator_core.ops.dispatch_emit import test_leg_freshness

    frozen = SimpleNamespace(**{n: getattr(git_state, n) for n in dir(git_state) if not n.startswith("__")})
    frozen.head_sha = lambda *_a, **_k: "0" * 40
    monkeypatch.setattr(test_leg_freshness, "git_state", frozen)


def _record(root: Path, run_id: str = RUN, names=("ask.md", "run.json")) -> None:
    for name in names:
        _write(root, f"{RECORD_DIR_ROOT}/{run_id}/{name}", "{}\n" if name == "run.json" else f"{name}\n")


def _chunks(root: Path, chunks: dict) -> None:
    built = []
    for cid, paths in chunks.items():
        _write(root, f"reports/{cid}.md", f"DONE: {cid}\n")
        for p in paths:
            _write(root, p, f"{p} = 1\n")
        built.append(ChunkCommit(id=cid, title=cid, paths=tuple(paths), report=f"reports/{cid}.md"))
    marker = render_marker(CommitRequest(chunks=tuple(built), session_id=None, repo_root=None, plan_path=None))
    _write(root, "run.mjs", f"{marker}\n")


def _call(root: Path, halted: dict | None = None, **extra) -> dict:
    params = {"script_path": "run.mjs", "run_id": RUN, HALTED_RECORD_PARAM: halted or LEDGER, **extra}
    return land_run_halt.land(root, root, params)


def _sha(out: dict) -> str:
    """The halt commit's sha: ``sha`` when the run landed, ``halt_commit.sha`` when the commit holds the records only."""
    return out["sha"] or out["halt_commit"]["sha"]


def _names(root: Path, sha: str) -> list:
    return _git(root, "show", "--name-only", "--format=", sha).split()


def _message(root: Path) -> str:
    return _git(root, "log", "-1", "--format=%B")


def test_record_dir_lands_with_the_halt_in_the_message(repo):
    _record(repo)

    out = _call(repo, {"halted": "refusal", "reason": "estimate L needs a PM touchpoint"})

    assert out["committed"] is True, out
    assert _names(repo, out["sha"]) == [f"{RECORD_DIR_ROOT}/{RUN}/{n}" for n in ("ask.md", "halted.json", "run.json")]
    message = _message(repo)
    assert "Halted-By: refusal" in message and "Halt-Reason: estimate L needs a PM touchpoint" in message
    assert _git(repo, "diff", "--cached", "--name-only") == ""


def test_peer_held_path_is_withheld_whole(repo, monkeypatch):
    _record(repo)
    _chunks(repo, {"C1": ["done.py"], "C2": ["other.py"]})

    def fake(root, paths, holds=None, own_sid=None, abandoned_holds=None, held_out=None):
        holds.extend((p, "peer-sid") for p in paths if p == "other.py")
        return []

    monkeypatch.setattr(commit_v2, "_peer_claim_warnings", fake)

    out = _call(repo, LEDGER, **PASSING)

    assert out["withheld"] == {"other.py": "peer-held", "done.py": land_run_halt.HALT_RECORD_ONLY}
    assert out["peer_held_by"] == [{"session": "peer-sid", "paths": ["other.py"]}]
    names = _names(repo, _sha(out))
    assert "done.py" not in names and "other.py" not in names


def test_token_is_released_not_spent_and_a_repeat_answers_already_landed(repo, frozen_marker_head):
    _record(repo)
    _write(repo, "run.mjs", "// script\n")
    token = run_token.mint(repo, RUN, "run.mjs")

    first = _call(repo, run_token=token)
    assert first["committed"] is True, first
    assert run_token.halt_admits(repo, RUN, token, "run.mjs")
    assert run_token.spent_receipt(repo, RUN, token, "run.mjs") is None

    again = _call(repo, run_token=token)
    assert again["committed"] is True and again["already_landed"] is True
    assert again["sha"] == first["sha"]
    assert run_token.halt_admits(repo, RUN, token, "run.mjs")
    assert run_token.spent_receipt(repo, RUN, token, "run.mjs") is None


def test_a_wrong_token_is_refused_before_any_write(repo):
    _record(repo)
    head = _git(repo, "rev-parse", "HEAD")

    out = _call(repo, run_token="not-a-token")

    assert out["refused"] == "run-token" and out["committed"] is False
    assert _git(repo, "rev-parse", "HEAD") == head
    assert not (repo / RECORD_DIR_ROOT / RUN / "halted.json").exists()


def test_a_not_run_verdict_withholds_record_only_and_records_not_run(repo):
    _record(repo)
    _chunks(repo, {"C1": ["done.py"]})

    out = _call(repo, targeted_tests={"status": "error", "tests_run": 0, "tests_failed": 0, "baseline": None})

    assert out["withheld"] == {"done.py": land_run_halt.HALT_RECORD_ONLY}
    assert "targeted-tests-failed" not in out["withheld"].values()
    assert "done.py" not in _names(repo, _sha(out))


def _marker(root: Path) -> dict:
    return json.loads((root / RECORD_DIR_ROOT / RUN / "halted.json").read_text(encoding="utf-8"))


def test_a_commit_halt_records_the_refusal_text_as_the_marker_reason(repo):
    _record(repo)

    _call(repo, {"halted": "commit", "refused": "terminal_commit params file was  never\nwritten"})

    assert _marker(repo)["reason"] == "terminal_commit params file was never written"


SESSION = "7f441137-d197-47b2-9b8f-5740218c6b21"
JOURNAL_SIZING = "state/sizings/2026-12/2026-12-11-journal-named-5cbe17.yaml"


def _journal(tmp_path: Path, monkeypatch, sizing_path: str, owner: str = RUN) -> None:
    wf = tmp_path / "projects" / "slug" / SESSION / "subagents" / "workflows" / "wf_1"
    wf.mkdir(parents=True)
    events = [
        {"type": "started", "agentId": "a1", "label": "gate"},
        {"type": "result", "agentId": "a1", "result": {"run_id": owner, "sizing_path": sizing_path}},
    ]
    (wf / "journal.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    from coordinator_core.usage import run_locate

    root = tmp_path / "projects"
    monkeypatch.setattr(run_locate, "session_dir_for", lambda sid, r=None: run_locate.Path(root / "slug" / sid))


def test_a_run_json_without_sizing_takes_the_journal_gate_sizing(repo, tmp_path_factory, monkeypatch):
    _record(repo)
    _write(repo, JOURNAL_SIZING, "name: x\n")
    _journal(tmp_path_factory.mktemp("journal"), monkeypatch, JOURNAL_SIZING)

    _call(repo, {"halted": "refusal", "reason": "r"}, session_id=SESSION)

    assert _marker(repo)["sizing_rel"] == JOURNAL_SIZING


@pytest.mark.parametrize("named", ["state/sizings/missing.yaml", "../escape.yaml", "C:/abs/s.yaml", "/abs/s.yaml"])
def test_an_unreadable_or_uncontained_journal_sizing_records_none(repo, tmp_path_factory, monkeypatch, named):
    _record(repo)
    _journal(tmp_path_factory.mktemp("journal"), monkeypatch, named)

    _call(repo, {"halted": "refusal", "reason": "r"}, session_id=SESSION)

    assert not _marker(repo).get("sizing_rel")


def test_a_journal_owned_by_another_run_names_no_sizing(repo, tmp_path_factory, monkeypatch):
    _record(repo)
    _write(repo, JOURNAL_SIZING, "name: x\n")
    _journal(tmp_path_factory.mktemp("journal"), monkeypatch, JOURNAL_SIZING, owner=PEER_RUN)

    _call(repo, {"halted": "refusal", "reason": "r"}, session_id=SESSION)

    assert not _marker(repo).get("sizing_rel")


def test_a_headless_fire_journal_names_the_sizing_without_a_run_id_in_its_result(repo, tmp_path_factory, monkeypatch):
    from coordinator_core.ops.dispatch_emit import staged_stall

    _record(repo)
    _write(repo, JOURNAL_SIZING, "name: x\n")
    fire = tmp_path_factory.mktemp("fire")
    event = {"type": "result", "agentId": "a1", "result": {"sizing_path": JOURNAL_SIZING}}
    (fire / "journal.jsonl").write_text(json.dumps(event) + "\n", encoding="utf-8")
    monkeypatch.setattr(staged_stall, "fire_records_for_run", lambda root, run_id: [(fire / "rec.json", {"artifact_dir": str(fire)})])

    _call(repo, {"halted": "refusal", "reason": "r"})

    assert _marker(repo)["sizing_rel"] == JOURNAL_SIZING


def test_a_fire_record_journal_path_is_read_before_its_artifact_dir(repo, tmp_path_factory, monkeypatch):
    from coordinator_core.ops.dispatch_emit import staged_stall

    _record(repo)
    _write(repo, JOURNAL_SIZING, "name: x\n")
    fire = tmp_path_factory.mktemp("fire")
    event = {"type": "result", "agentId": "a1", "result": {"sizing_path": JOURNAL_SIZING}}
    named = fire / "named.jsonl"
    named.write_text(json.dumps(event) + "\n", encoding="utf-8")
    record = {"journal_path": str(named), "artifact_dir": str(fire / "absent")}
    monkeypatch.setattr(staged_stall, "fire_records_for_run", lambda root, run_id: [(fire / "rec.json", record)])

    _call(repo, {"halted": "refusal", "reason": "r"})

    assert _marker(repo)["sizing_rel"] == JOURNAL_SIZING


def test_a_fire_records_driver_session_journal_owning_the_run_names_the_sizing(repo, tmp_path_factory, monkeypatch):
    from coordinator_core.ops.dispatch_emit import staged_stall

    _record(repo)
    _write(repo, JOURNAL_SIZING, "name: x\n")
    _journal(tmp_path_factory.mktemp("journal"), monkeypatch, JOURNAL_SIZING)
    monkeypatch.setattr(
        staged_stall, "fire_records_for_run", lambda root, run_id: [(Path("rec.json"), {"driver_session_id": SESSION})]
    )

    _call(repo, {"halted": "refusal", "reason": "r"})

    assert _marker(repo)["sizing_rel"] == JOURNAL_SIZING


def test_a_session_journal_without_the_run_id_is_not_trusted(repo, tmp_path_factory, monkeypatch):
    _record(repo)
    _write(repo, JOURNAL_SIZING, "name: x\n")
    _journal(tmp_path_factory.mktemp("journal"), monkeypatch, JOURNAL_SIZING, owner="")

    _call(repo, {"halted": "refusal", "reason": "r"}, session_id=SESSION)

    assert not _marker(repo).get("sizing_rel")


def test_a_run_json_sizing_outranks_the_journal(repo, tmp_path_factory, monkeypatch):
    own = "state/sizings/2026-12/2026-12-11-own-aaaaaa.yaml"
    _record(repo)
    _write(repo, own, "name: own\n")
    _write(repo, JOURNAL_SIZING, "name: x\n")
    _write(repo, f"{RECORD_DIR_ROOT}/{RUN}/run.json", json.dumps({"sizing_rel": own}))
    _journal(tmp_path_factory.mktemp("journal"), monkeypatch, JOURNAL_SIZING)

    _call(repo, {"halted": "refusal", "reason": "r"}, session_id=SESSION)

    assert _marker(repo)["sizing_rel"] == own


def test_a_refusal_halt_records_its_reason_on_the_marker(repo):
    _record(repo)

    _call(repo, {"halted": "refusal", "reason": "estimate L needs a PM touchpoint"})

    assert _marker(repo)["reason"] == "estimate L needs a PM touchpoint"


def test_a_halt_other_than_ledger_check_lands_the_record_only(repo):
    _record(repo)
    _chunks(repo, {"C1": ["done.py"]})

    out = _call(repo, {"halted": "refusal", "reason": "x"})

    assert out["withheld"] == {"done.py": land_run_halt.HALT_RECORD_ONLY}
    assert "done.py" not in _names(repo, _sha(out))
    assert halted_run.halted_withheld(repo / RECORD_DIR_ROOT / RUN) == {"done.py": land_run_halt.HALT_RECORD_ONLY}


def test_record_only_product_is_kept_fingerprinted_for_the_refire(repo):
    from coordinator_core.ops.dispatch_emit import kept_work

    _record(repo)
    _chunks(repo, {"C1": ["done.py"]})

    out = _call(repo, {"halted": "refusal", "reason": "x"})

    assert out["withheld"] == {"done.py": land_run_halt.HALT_RECORD_ONLY}
    kept = kept_work.read(repo / RECORD_DIR_ROOT / RUN)
    assert kept["chunks"]["C1"]["paths"]["done.py"] == kept_work.fingerprint(repo, "done.py")
    assert "done.py" in kept_work.held_paths(repo, ["done.py"])


def test_a_live_peer_runs_undeclared_dirt_is_neither_landed_nor_listed(repo):
    """Closed membership: the peer's dirty plan and its record dir are not this run's paths."""
    _record(repo)
    _record(repo, PEER_RUN, ("ask.md",))
    _write(repo, "docs/plans/peer.md", "peer, edited by its own live run\n")
    _chunks(repo, {"C1": ["done.py"]})

    out = _call(repo, LEDGER, **PASSING)

    names = _names(repo, _sha(out))
    assert "docs/plans/peer.md" not in names
    assert not any(n.startswith(f"{RECORD_DIR_ROOT}/{PEER_RUN}/") for n in names)
    assert "done.py" not in names and out["withheld"]["done.py"] == land_run_halt.HALT_RECORD_ONLY
    listed = str(out.get("withheld", "")) + str(out.get("run_artifacts")) + str(out.get("run_artifact_residue", ""))
    assert "peer.md" not in listed and PEER_RUN not in listed
    status = _git(repo, "status", "--porcelain", "-uall")
    assert "docs/plans/peer.md" in status and PEER_RUN in status


def test_a_tracked_record_file_deleted_from_disk_lands_as_a_removal(repo):
    _record(repo, names=("ask.md", "run.json", "notes.md"))
    _git(repo, "add", RECORD_DIR_ROOT)
    _git(repo, "commit", "-q", "-m", "record")
    (repo / RECORD_DIR_ROOT / RUN / "notes.md").unlink()

    out = _call(repo, {"halted": "refusal", "reason": "x"})

    assert out["committed"] is True, out
    assert f"Removes: {RECORD_DIR_ROOT}/{RUN}/notes.md" in _message(repo)
    assert f"{RECORD_DIR_ROOT}/{RUN}/notes.md" not in _git(repo, "ls-tree", "-r", "--name-only", "HEAD")


def test_run_withhold_keeps_a_dirty_declared_path_out_of_the_halt_commit(repo):
    from coordinator_core.ops.dispatch_emit import run_withhold

    _record(repo)
    _chunks(repo, {"C1": ["done.py"], "C2": ["peer_owned.py"]})
    run_withhold.record(repo / RECORD_DIR_ROOT / RUN, [{"path": "peer_owned.py", "reason": "owned by peer run d238dc"}], "t")

    out = _call(repo, LEDGER, **PASSING)

    assert out["withheld"] == {"peer_owned.py": "owned by peer run d238dc", "done.py": land_run_halt.HALT_RECORD_ONLY}
    names = _names(repo, _sha(out))
    assert "done.py" not in names and "peer_owned.py" not in names


def test_nothing_changed_commits_nothing(repo, frozen_marker_head):
    _record(repo)
    _call(repo, {"halted": "refusal", "reason": "x"})
    _call(repo, {"halted": "refusal", "reason": "x"})  # the first landing records the ask's provenance into the marker
    head = _git(repo, "rev-parse", "HEAD")

    out = _call(repo, {"halted": "refusal", "reason": "x"})

    assert out["committed"] is False and out["nothing_to_commit"] is True
    assert _git(repo, "rev-parse", "HEAD") == head
    assert "withheld_own_delta" not in out and "withheld_own_delta_receipt" not in out
    assert not [n for n in _git(repo, "ls-tree", "-r", "--name-only", "HEAD").split() if n.endswith("withheld-own-delta.json")]
    assert not (repo / RECORD_DIR_ROOT / RUN / "withheld-own-delta.json").exists()


@pytest.mark.deliberate_wall_clock(reason="bounds a stalled sibling status write that must not hold the landing past its deadline")
def test_stalled_sibling_status_write_lands_with_a_named_reconcilable_outcome(repo, monkeypatch):
    import threading
    import time

    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract
    from coordinator_core.session import claimed_write

    status = repo / contract.status_rel(RUN)
    _write(repo, contract.status_rel(RUN), '{"status": "running"}\n')
    _record(repo)
    gate = threading.Event()
    monkeypatch.setattr(claimed_write, "replace_text", lambda *_a, **_k: gate.wait(10))
    try:
        t0 = time.perf_counter()
        out = _call(repo, LEDGER, **PASSING)
        assert time.perf_counter() - t0 < 8
    finally:
        gate.set()
    assert out["committed"] is True, out
    assert out["siblings"]["status_write"] == "deadline-missed"
    assert out["siblings"]["run_id"] == RUN and out["siblings"]["path"] == status.as_posix()
    assert out["siblings"]["released"] == []


class _Hang(BaseException):
    """Stands in for a land that never returns: nothing after the raise runs."""


def test_a_land_that_never_returns_leaves_a_halt_record_the_landed_op_accepts(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import halted_run_landed

    monkeypatch.setattr(halted_run_landed, "_launch", lambda root, run_id: True)
    _record(repo)
    _chunks(repo, {"C1": ["done.py"]})

    def hang(*_a, **_k):
        raise _Hang

    monkeypatch.setattr(land_run_halt, "done_chunks", hang)  # the first leg that used to precede the marker
    with pytest.raises(_Hang):
        _call(repo, LEDGER, **PASSING)
    assert halted_run.read_strict_run(repo / RECORD_DIR_ROOT / RUN)["status"] == halted_run.STATUS_HALTED

    sha = _git(repo, "rev-parse", "HEAD").strip()
    out = halted_run_landed._handler({"run_id": RUN, "sha": sha}, repo)

    assert "never ran" not in str(out.get("error")), out
    assert out["ok"] is True, out


def test_without_a_record_dir_a_hung_land_still_refuses_the_landed_op(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import halted_run_landed

    monkeypatch.setattr(land_run_halt, "done_chunks", lambda *_a, **_k: (_ for _ in ()).throw(_Hang()))  # no record dir was seeded
    with pytest.raises(_Hang):
        _call(repo, LEDGER, **PASSING)

    out = halted_run_landed._handler({"run_id": RUN, "sha": _git(repo, "rev-parse", "HEAD").strip()}, repo)

    assert out["ok"] is False and "never ran" in out["error"]


@pytest.mark.parametrize(
    "halted, expect",
    [
        ({"halted": "criterion_not_met", "blocker": "failing_test"}, True),
        ({"halted": "review_blocked", "blocker": "failing_test"}, True),
        ({"halted": "criterion_not_met"}, False),
        ({"halted": "criterion_not_met", "blocker": "other"}, False),
        ({"halted": "refusal", "blocker": "failing_test"}, False),
    ],
)
def test_criterion_not_met_test_blocker_is_a_test_blocker_halt(halted, expect):
    assert land_run_halt.is_test_blocker_halt(halted) is expect
    assert land_run_halt.marker_kind(halted) == ("ledger-check" if expect else halted["halted"])
