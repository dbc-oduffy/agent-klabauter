"""`own_hunk_candidate.close_over`: the staged paths that leave with a withheld path (case 7: a consumer of
a definition only the withheld worktree content has; case 5: a test of a withheld module)."""

from __future__ import annotations


import pytest

from coordinator_core.ops.dispatch_emit import own_hunk_candidate as ohc
from coordinator_core.testing import git_setup


PRODUCER = "pkg/producer.py"
CONSUMER = "pkg/consumer.py"
OUTER = "pkg/outer.py"
TEST = "pkg/tests/test_producer.py"
ROW_TEST = "pkg/tests/test_rowcheck.py"
PLAN = "docs/plans/p.md"
SPINE = """# plan

## Tasks

```yaml plan-tasks
- id: R1
  title: row one
  disposition: open
  writes:
    - pkg/producer.py
    - pkg/tests/test_rowcheck.py
```
"""
PRODUCER_HEAD = "def verify(x):\n    return x\n"
PRODUCER_LIVE = "def verify(x, leg=None):\n    return x\n\n\ndef fresh():\n    return 1\n"


def test_an_unreadable_root_returns_empty_and_never_raises(tmp_path):
    assert ohc.close_over(tmp_path / "missing", [CONSUMER], [PRODUCER]) == {}


def test_candidate_refuses_a_file_past_the_match_bound_as_coarse(tmp_path):
    head = "".join(f"line{i}\n" for i in range(1, 1501)).encode()
    tree = head.replace(b"line1\n", b"EDIT1\n", 1).replace(b"line1500\n", b"EDIT1500\n", 1)

    res = ohc.candidate(tmp_path, "ask-20261114T100000-aaaaaa", "pkg/big.py", head, tree, declared=True)

    assert res["refused"] == ohc.COARSE and "bytes" not in res


def test_one_line_edits_near_both_ends_of_a_400_line_file_split_into_two_exact_blocks():
    head = [f"line {i:03d}".encode() for i in range(1, 401)]
    keys = [*head]
    keys[1], keys[398] = b"edit 002", b"edit 399"

    ops = ohc.split_opcodes(head, keys)

    assert [(tag, i1, i2) for tag, i1, i2, _j1, _j2 in ops] == [("replace", 1, 2), ("replace", 398, 399)]
    assert not any(ohc.is_coarse_span(i1, i2, j1, j2) for _tag, i1, i2, j1, j2 in ops)


def test_a_replace_past_the_bound_with_no_shared_line_is_coarse_and_a_long_pure_insert_is_not():
    head = [f"line {i:03d}".encode() for i in range(1, 401)]
    rewritten = [f"new {i:03d}".encode() for i in range(1, 401)]
    grown = [*head, *(f"tail {i:03d}".encode() for i in range(300))]

    (replace,) = ohc.split_opcodes(head, rewritten)
    (insert,) = ohc.split_opcodes(head, grown)

    assert ohc.is_coarse_span(*replace[1:])
    assert insert[0] == "insert" and not ohc.is_coarse_span(*insert[1:])


LINEAGE_FILE = "pkg/shared.py"
WARP_RUN = "warp-2026-12-11-lineage-aaaaaa-20261211T100000-111111"
ASK_RUN = "ask-20261211T090000-aaaaaa"
STRANGER = "ask-20261209T172456-9d8afa"


def _lineage_body(**edits: str) -> bytes:
    rows = [f"x_{i} = {i}" for i in range(1, 61)]
    for line, text in edits.items():
        rows[int(line[1:]) - 1] = text
    return ("\n".join(rows) + "\n").encode("utf-8")


@pytest.fixture
def lineage_repo(tmp_path, monkeypatch):
    import subprocess

    from coordinator_core.win_portability import no_console_creationflags

    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)

    def git(*args, data=None):
        return git_setup.run(["git", *args], cwd=str(root), input=data, capture_output=True, check=True,
                              **no_console_creationflags()).stdout.decode().strip()

    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    git("config", "core.autocrlf", "false")
    (root / LINEAGE_FILE).write_bytes(_lineage_body())
    git("add", ".")
    git("commit", "-q", "-m", "seed")
    return root, git


def _keep(git, root, run_id, data):
    import json

    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    sha = git("hash-object", "-w", "--stdin", data=data)
    rdir = root / RECORD_DIR_ROOT / run_id
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "kept.json").write_text(json.dumps({"chunks": {"C1": {"paths": {LINEAGE_FILE: sha}}}}), encoding="utf-8")
    return rdir


@pytest.mark.spawns_process
def test_a_lineage_member_record_is_own_and_a_stranger_record_stays_foreign(lineage_repo):
    import json

    root, git = lineage_repo
    hunk = _lineage_body(x30="x_30 = 'HUNK'")
    _keep(git, root, ASK_RUN, hunk)
    (_keep(git, root, WARP_RUN, _lineage_body())).joinpath("run.json").write_text(
        json.dumps({"resumed_from": ASK_RUN}), encoding="utf-8")

    own = ohc.candidate(root, WARP_RUN, LINEAGE_FILE, _lineage_body(), hunk, declared=False)

    assert own["excluded"] == [] and own["bytes"] == hunk
    assert ASK_RUN not in ohc._peer_dirs(root, WARP_RUN, LINEAGE_FILE)

    _keep(git, root, STRANGER, _lineage_body(x40="x_40 = 'OTHER'"))
    tree = _lineage_body(x30="x_30 = 'HUNK'", x40="x_40 = 'OTHER'")

    res = ohc.candidate(root, WARP_RUN, LINEAGE_FILE, _lineage_body(), tree, declared=False)

    assert [e["owner"] for e in res["excluded"]] == [STRANGER]
    assert STRANGER in ohc._peer_dirs(root, WARP_RUN, LINEAGE_FILE)


@pytest.mark.spawns_process
def test_a_resumed_dead_run_does_not_own_lines_a_peer_rewrote_meanwhile(lineage_repo):
    import json

    root, git = lineage_repo
    dead = _keep(git, root, ASK_RUN, _lineage_body(x30="x_30 = 'MINE'", x40="x_40 = 'MINE'"))
    tree = _lineage_body(x30="x_30 = 'MINE'", x40="x_40 = 'PEER'")
    _keep(git, root, STRANGER, tree)

    def split(run, status):
        (dead / "halted.json").write_text(json.dumps({"status": status, "halted": "abandoned"}), encoding="utf-8")
        return ohc.candidate(root, run, LINEAGE_FILE, _lineage_body(), tree, declared=False)

    assert split(STRANGER, "halted")["excluded"] == []
    res = split(ASK_RUN, "resumed")

    assert [(e["owner"], e["lines"]) for e in res["excluded"]] == [(STRANGER, "40")]
    assert res["bytes"] == _lineage_body(x30="x_30 = 'MINE'")
