"""review.prep at default arguments freezes the run's own footprint among hundreds of peer-dirty files.

Reproduces the 794-file shape at small scale: a run with declared writes, many peer files edited
after the stage marker by sessions the claim index does not hold, and the run's own writes. The
frozen product set is the declared footprint and no declared path with a delta is `no-delta`.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep as rp
from coordinator_core.testing import git_setup
from coordinator_core.ops.tests.conftest import stub_own_write_claims
from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot as snap
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

SESSION = "sess-own"
RUN = "warp-2026-11-12-scope-aaaaaa-20261112T000000-bbbbbb"
OWN = [f"own/mod_{i}.txt" for i in range(5)]
PEERS = [f"peer/dir_{i % 5}/file_{i}.txt" for i in range(50)]


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "T")
    files = {rel: "v1\n" for rel in [*OWN, *PEERS]}
    files["docs/plans/p.md"] = "---\nplan_id: pln-test-1\n---\n\n# p\n"
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8", newline="\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "init")
    record = record_dir(tmp_path, RUN)
    record.mkdir(parents=True, exist_ok=True)
    (record / "manifest.json").write_text(json.dumps({"review_declared_paths": OWN}), encoding="utf-8", newline="\n")
    snap.write_snapshot(tmp_path, record)
    time.sleep(0.05)
    for rel in OWN:
        (tmp_path / rel).write_text("own v2\n", encoding="utf-8", newline="\n")
    for rel in PEERS:
        (tmp_path / rel).write_text("peer v2\n", encoding="utf-8", newline="\n")
    return tmp_path


def _prep(repo: Path) -> dict:
    return rp._handler(
        {
            "run_id": RUN,
            "base": _git(repo, "rev-parse", "HEAD").strip(),
            "worktree": True,
            "plan_path": "docs/plans/p.md",
            "session_id": SESSION,
        },
        repo,
    )


def test_default_prep_freezes_only_the_run_footprint_among_peer_dirt(repo):
    reply = _prep(repo)
    assert reply["error"] is None
    assert set(reply["reviewed_sha256"]) == set(OWN)
    assert reply["product_files"] == len(OWN)
    diff = Path(reply["whole_diff_path"]).read_text(encoding="utf-8")
    assert not any(p in diff for p in PEERS)
    assert all(f"diff --git a/{p} b/{p}" in diff for p in OWN)
    assert [e for e in reply["excluded"] if e["path"] in OWN] == []
    assert sorted(f for s in reply["slices"] for f in s["files"]) == sorted(OWN)


def test_peer_dirt_adopted_nothing_when_run_edits_are_all_declared(repo):
    assert _prep(repo)["undeclared_edits"] == []


@pytest.fixture
def own_session_claims(monkeypatch):
    stub_own_write_claims(monkeypatch, SESSION)


def _record_own_touches(repo: Path, *paths: str) -> None:
    from coordinator_core.session import core, touch_record

    sink = touch_record.sink_path(Path(core.sessions_dir(str(repo))) / SESSION)
    for rel in paths:
        touch_record.append_event(
            sink, session_id=SESSION, agent_id=None, verb=touch_record.VERB_TOUCH, path=rel, kind=touch_record.KIND_WRITE
        )


def test_a_few_stray_edits_are_still_adopted(repo, own_session_claims):
    stray = PEERS[:3]
    _record_own_touches(repo, *stray)
    for rel in PEERS:
        if rel not in stray:
            (repo / rel).write_text("v1\n", encoding="utf-8", newline="\n")
    reply = _prep(repo)
    assert reply["undeclared_edits"] == sorted(stray)
    assert set(reply["reviewed_sha256"]) == set(OWN) | set(stray)


def test_declared_path_with_a_product_delta_is_never_no_delta(repo, monkeypatch):
    def partition_missing_one(repo_root, base, paths, slice_prefix, **kwargs):
        diff_path = kwargs["whole_diff"]({})["diff_path"]
        return {
            "verdict": "PARTITION-MANDATORY",
            "error": None,
            "slices": [{"slice_id": f"{slice_prefix}-1", "paths": OWN[1:], "diff_path": diff_path}],
        }

    monkeypatch.setattr(rp, "partition_slices", partition_missing_one)
    excluded = [e["path"] for e in _prep(repo)["excluded"]]
    assert OWN[0] not in excluded


def _restore_clean(repo: Path, rels) -> None:
    """Rewrite ``rels`` to the committed bytes and stamp the index's recorded mtime, so the worktree
    stat matches the index without a git spawn (``update-index --refresh`` does not resync it on Windows)."""
    from coordinator_core.git import git_index

    entries = git_index.parse_index_identity(repo)
    for rel in rels:
        (repo / rel).write_text("v1\n", encoding="utf-8", newline="\n")
        entry = entries[rel]
        stamp = entry.mtime * 1_000_000_000 + entry.mtime_nsec
        os.utime(repo / rel, ns=(stamp, stamp))


def test_run_with_clean_declared_paths_adopts_no_foreign_dirt(repo):
    _restore_clean(repo, [*OWN, *PEERS[rp.MAX_ADOPTED_UNDECLARED - 6 :]])
    stray = [p for p in PEERS if (repo / p).read_text(encoding="utf-8") != "v1\n"]
    assert 0 < len(stray) <= rp.MAX_ADOPTED_UNDECLARED
    assert rp.undeclared_edits_for_run(repo, RUN, OWN, SESSION) == []


PRED = "ask-20261130T000845-d25a5c"
PEER = "ask-20261130T100001-bbbbbb"
PRED_NAMES = (
    "engine-identity.jsonl", "halted.json", "notes.jsonl", "run-baton.json",
    "run-outcome.json", "run-stage.json", "run.json", "write_prints.json",
)
PRED_RECORDS = [f"state/warp/{PRED}/{n}" for n in PRED_NAMES]
OWN_STATE = "state/audits/c3-own.json"
OWN_RECORD = f"state/warp/{RUN}/withheld-note.json"
SHARED = "pkg/shared.py"
BIG = "pkg/big.py"
OWN_LINE, PEER_LINE = "x_50 = 'OWN'", "x_110 = 'PEER'"


class _Found(dict):
    recorded_kind = None


def _body(**edits: str) -> str:
    rows = [f"x_{i} = {i}" for i in range(1, 201)]
    for line, text in edits.items():
        rows[int(line.split("_")[1]) - 1] = text
    return "\n".join(rows) + "\n"


def _record_text(name: str, version: int) -> str:
    if version == 1:
        return '{"status": "superseded"}\n' if name.endswith(".json") else '{"n": 0}\n'
    if name.endswith(".jsonl"):
        return "".join(json.dumps({"n": i}) + "\n" for i in range(75))
    return json.dumps({"status": "superseded", "pad": list(range(75))}, indent=1) + "\n"


def _blob(repo: Path, text: str) -> str:
    return subprocess.run(
        ["git", "hash-object", "-w", "--stdin"], cwd=str(repo), input=text.encode("utf-8"), capture_output=True,
        check=True, **no_console_creationflags(),
    ).stdout.decode().strip()


def _print(repo: Path, run: str, path: str, text: str, at: float) -> None:
    sha = _blob(repo, text)
    rdir = record_dir(repo, run)
    rdir.mkdir(parents=True, exist_ok=True)
    with (rdir / "print_log.jsonl").open("a", encoding="utf-8", newline="\n") as log:
        log.write(json.dumps({"path": path, "sha": sha, "at": at, "window_start": at - 1}) + "\n")
    (rdir / "write_prints.json").write_text(json.dumps({path: sha}), encoding="utf-8", newline="\n")


def _manifest(repo: Path, run: str, declared: list) -> None:
    rdir = record_dir(repo, run)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "manifest.json").write_text(json.dumps({"review_declared_paths": declared}), encoding="utf-8", newline="\n")


def _sha(repo: Path, rel: str) -> str:
    import hashlib

    return hashlib.sha256((repo / rel).read_bytes()).hexdigest()


@pytest.fixture
def halted_repo(tmp_path, monkeypatch):
    from coordinator_core.ops import warp_run_deliverable
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.session import claim_index, liveness

    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "T")
    _git(tmp_path, "config", "core.autocrlf", "false")
    files = {
        SHARED: _body(), BIG: "".join(f"b_{i} = {i}\n" for i in range(600)),
        OWN_STATE: '{"v": 1}\n', OWN_RECORD: '{"v": 1}\n', "docs/plans/p.md": "---\nplan_id: pln-test-1\n---\n\n# p\n",
        **{rel: _record_text(rel, 1) for rel in PRED_RECORDS},
    }
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8", newline="\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "init")
    _manifest(tmp_path, RUN, [SHARED, OWN_STATE])
    withheld = {rel: "halt-record-only" for rel in PRED_RECORDS} | {OWN_RECORD: "halt-record-only"}
    (record_dir(tmp_path, RUN) / "halted.json").write_text(
        json.dumps({"status": "halted", "run_artifacts": {"withheld": withheld}}), encoding="utf-8"
    )
    monkeypatch.setattr(claim_index, "lookup", lambda paths, **kw: _Found({p: [] for p in paths}))
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: False)
    monkeypatch.setattr(liveness, "session_abandoned", lambda sid, cwd=None: False)
    monkeypatch.setattr(warp_run_deliverable, "live_run_write_claims", lambda *a, **kw: {})
    monkeypatch.setattr(run_token, "is_live", lambda root, rid: rid == PEER)
    time.sleep(0.05)
    tree = _body(x_50=OWN_LINE, x_110=PEER_LINE)
    _print(tmp_path, PEER, SHARED, _body(x_110=PEER_LINE), 100.0)
    _print(tmp_path, RUN, SHARED, tree, 201.0)
    (tmp_path / SHARED).write_text(tree, encoding="utf-8", newline="\n")
    (tmp_path / OWN_STATE).write_text('{"v": 2, "owned": true}\n', encoding="utf-8", newline="\n")
    (tmp_path / OWN_RECORD).write_text('{"v": 2}\n', encoding="utf-8", newline="\n")
    for rel in PRED_RECORDS:
        (tmp_path / rel).write_text(_record_text(rel, 2), encoding="utf-8", newline="\n")
    return tmp_path


def _frozen(reply: dict) -> str:
    return "".join(Path(s["diff_path"]).read_text(encoding="utf-8") for s in reply["slices"])


def _section(diff: str, rel: str) -> str:
    return next((s for s in re.split(r"(?m)^(?=diff --git )", diff) if s.startswith(f"diff --git a/{rel} b/")), "")


def test_predecessor_records_a_halt_withheld_never_enter_the_frozen_review(halted_repo):
    before = {rel: _sha(halted_repo, rel) for rel in PRED_RECORDS}
    expected_state = _git(halted_repo, "diff", "HEAD", "--", OWN_STATE)

    reply = _prep(halted_repo)

    assert reply["error"] is None, reply
    whole = Path(reply["whole_diff_path"]).read_text(encoding="utf-8")
    for rel in PRED_RECORDS:
        assert f"a/{rel} " not in whole and rel not in _frozen(reply) and rel not in reply["foreign_claims"], rel
    assert _section(whole, OWN_STATE).split("@@", 1)[1:] == expected_state.split("@@", 1)[1:] != []
    assert f"+{OWN_LINE}" in whole and PEER_LINE not in whole
    assert [h for h in reply["shared_hunks"] if h["path"] == SHARED] == [
        {"path": SHARED, "owner": PEER, "outcome": "narrowed"}
    ]
    assert {rel: _sha(halted_repo, rel) for rel in PRED_RECORDS} == before


def test_partitioned_review_keeps_every_owned_slice_and_adds_no_predecessor_slice(halted_repo):
    (halted_repo / BIG).write_text("".join(f"b_{i} = {i + 1}\n" for i in range(600)), encoding="utf-8", newline="\n")
    _manifest(halted_repo, RUN, [SHARED, OWN_STATE, BIG])

    reply = _prep(halted_repo)

    assert reply["error"] is None, reply
    assert reply["verdict"] == "PARTITION-MANDATORY"
    sliced = sorted(f for s in reply["slices"] for f in s["files"])
    assert sliced == sorted([BIG, SHARED, OWN_STATE, OWN_RECORD])
    assert not [f for f in sliced if f.startswith(f"state/warp/{PRED}/")]


def test_a_predecessor_record_the_run_manifest_declares_stays_frozen(halted_repo):
    _manifest(halted_repo, RUN, [SHARED, OWN_STATE, PRED_RECORDS[1]])

    reply = _prep(halted_repo)

    whole = Path(reply["whole_diff_path"]).read_text(encoding="utf-8")
    assert f"diff --git a/{PRED_RECORDS[1]} b/" in whole
    assert not [rel for rel in PRED_RECORDS if rel != PRED_RECORDS[1] and f"a/{rel} " in whole]


def test_an_unreadable_leg_footprint_drops_no_predecessor_record(halted_repo):
    (record_dir(halted_repo, RUN) / "leg-footprint.json").write_text("{not json", encoding="utf-8", newline="\n")

    reply = _prep(halted_repo)

    whole = Path(reply["whole_diff_path"]).read_text(encoding="utf-8")
    assert all(f"diff --git a/{rel} b/" in whole for rel in PRED_RECORDS)


def test_the_runs_own_withheld_record_is_not_a_predecessor_record(halted_repo):
    reply = _prep(halted_repo)

    assert f"diff --git a/{OWN_RECORD} b/" in Path(reply["whole_diff_path"]).read_text(encoding="utf-8")
