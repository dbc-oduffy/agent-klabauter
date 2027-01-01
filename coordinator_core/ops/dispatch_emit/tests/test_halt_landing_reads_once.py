"""A halt landing reads each run record once, loads the plan once and never imports ask_compose."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

from coordinator_core.git import call_io_scope
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import delivery_credit, halted_record_request, halted_run
from coordinator_core.ops.dispatch_emit import run_lineage, stranded_sibling
from coordinator_core.ops.dispatch_emit import own_hunk_candidate as ohc
from coordinator_core.ops.dispatch_emit.ask_contract import HALT_PLAN_FIELD, RECORD_DIR_ROOT

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SIZING = "state/sizings/2026-12/2026-12-23-reads-once-abc123.yaml"
ASK = "ask-20261201T000000-abc123"
RUN = "warp-2026-12-23-reads-once-abc123-20261223T000000-d4e5f6"
BROKEN = "warp-2026-12-22-broken-20261222T000000-111111"
LANDED = "warp-2026-12-22-landed-20261222T000000-222222"
PEER = "warp-2026-12-22-peer-20261222T000000-333333"
PATHS = [f"pkg/m{i:02d}.py" for i in range(20)]
REPO = Path(__file__).resolve().parents[4]

_SINK: list = []


def _audit(event: str, args: tuple) -> None:
    if _SINK and event in ("open", "os.scandir", "os.listdir"):
        _SINK[-1].append((event, args))


sys.addaudithook(_audit)


def _git(root: Path, *args: str, data: bytes | None = None) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(root), input=data, capture_output=True, check=True, creationflags=_NO_WINDOW
    ).stdout.decode().strip()


def _record(root: Path, run_id: str, **files: object) -> Path:
    rdir = root / RECORD_DIR_ROOT / run_id
    rdir.mkdir(parents=True, exist_ok=True)
    for name, doc in files.items():
        target = rdir / (name.replace("_", "-") + ".json")
        target.write_text(doc if isinstance(doc, str) else json.dumps(doc), encoding="utf-8")
    return rdir


@pytest.fixture()
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "core.autocrlf", "false")
    for path in PATHS:
        (root / path).write_bytes(b"a = 1\n")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")
    _record(root, ASK, run={"sizing_rel": SIZING})
    _record(root, RUN, run={"sizing_rel": SIZING, "resumed_from": ASK}, manifest={"write_baseline": {}})
    _record(root, BROKEN, run="{not json")
    peer_kept = _git(root, "hash-object", "-w", "--stdin", data=b"a = 1\nb = 2\n")
    for run_id in (LANDED, PEER):
        rdir = _record(root, run_id, run={"sizing_rel": "state/sizings/other-999999.yaml"})
        kept = {"chunks": {"C1": {"paths": {p: peer_kept for p in PATHS}}}}
        (rdir / "kept.json").write_text(json.dumps(kept), encoding="utf-8")
    _record(root, LANDED, halted={"status": "landed", "sha": "f" * 40, "sizing_rel": "state/sizings/other-999999.yaml"})
    return root


def _candidates(root: Path) -> dict:
    return {p: ohc.candidate(root, RUN, p, b"a = 1\n", b"a = 1\nc = 3\n") for p in PATHS}


def test_candidate_lists_and_reads_each_record_once_and_answers_as_unscoped(repo):
    unscoped = _candidates(repo)

    events: list = []
    _SINK.append(events)
    try:
        with call_io_scope.call_io_scope():
            scoped = _candidates(repo)
    finally:
        _SINK.pop()

    assert scoped == unscoped
    base = os.path.realpath(repo / RECORD_DIR_ROOT)
    listings, reads = 0, Counter()
    for event, args in events:
        if not isinstance(args[0], (str, os.PathLike)):
            continue
        target = os.path.realpath(args[0])
        if event == "open":
            flags = args[2] if len(args) > 2 and isinstance(args[2], int) else 0
            if target.startswith(base + os.sep) and not flags & (os.O_WRONLY | os.O_RDWR):
                reads[os.path.relpath(target, base)] += 1
        elif target == base:
            listings += 1
    assert listings == 1
    assert reads[os.path.join(RUN, "run.json")] == 1
    assert {name: n for name, n in reads.items() if n > 1} == {}


def test_one_scan_and_one_mtime_pass_serve_every_cap_and_the_lineage_index(repo, monkeypatch):
    base = repo / RECORD_DIR_ROOT
    for i, path in enumerate(sorted(base.iterdir())):
        os.utime(path, (1_700_000_000 + i, 1_700_000_000 + i))
    (base / "loose-file").write_text("x", encoding="utf-8")
    asks = [("", 64), (RUN, 64), (RUN, 1), (PEER, 2)]
    plain = [stranded_sibling.recent_run_dirs(base, exclude, cap) for exclude, cap in asks]
    plain_ids = run_lineage.run_lineage_ids(repo, RUN)

    passes: list = []
    real = stranded_sibling._dirs_newest_first
    monkeypatch.setattr(stranded_sibling, "_dirs_newest_first", lambda b: passes.append(b) or real(b))
    events: list = []
    _SINK.append(events)
    try:
        with call_io_scope.call_io_scope():
            scoped_ids = run_lineage.run_lineage_ids(repo, RUN)
            scoped = [stranded_sibling.recent_run_dirs(base, exclude, cap) for exclude, cap in asks]
    finally:
        _SINK.pop()

    assert (scoped, scoped_ids) == (plain, plain_ids)
    assert len(passes) == 1
    target = os.path.realpath(base)
    assert sum(
        1 for event, args in events
        if event != "open" and isinstance(args[0], (str, os.PathLike)) and os.path.realpath(args[0]) == target
    ) == 1


def test_a_failed_mtime_read_empties_the_dirs_but_not_the_names(repo, monkeypatch):
    base = repo / RECORD_DIR_ROOT

    def boom(_name):
        def get(_value):
            raise OSError("stat")
        return get

    with call_io_scope.call_io_scope():
        monkeypatch.setattr(stranded_sibling, "attrgetter", boom)
        assert stranded_sibling.recent_run_dirs(base) == []
        monkeypatch.undo()
        assert RUN in stranded_sibling.root_names(base)


@pytest.mark.parametrize("reason", ["some other reason", halted_run.NO_RUN_TOKEN_COMMIT_REASON])
def test_a_halt_marker_never_imports_ask_compose(tmp_path, reason):
    code = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "from coordinator_core.ops.dispatch_emit import halted_run\n"
        "rd = Path(sys.argv[1]) / 'state' / 'warp' / 'run-a'\n"
        "rd.mkdir(parents=True)\n"
        "halted_run.write_halt_marker(rd, halted='fire_ended', sizing_rel=None, reason=sys.argv[2],"
        ")\n"
        "doc = json.loads((rd / halted_run.HALTED_FILE).read_text(encoding='utf-8'))\n"
        "print(json.dumps([doc['reason'], doc['resume_command'],"
        " 'coordinator_core.ops.dispatch_emit.ask_compose' in sys.modules]))\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path), reason], cwd=str(REPO), capture_output=True, check=True,
        creationflags=_NO_WINDOW,
    ).stdout.decode()
    stored, resume, imported = json.loads(out.strip().splitlines()[-1])

    assert not imported
    assert resume
    assert stored == halted_run._reason_with_no_token_recovery(reason, resume)
    assert stored.startswith(reason)
    assert (resume in stored) == (reason == halted_run.NO_RUN_TOKEN_COMMIT_REASON)


def test_the_spelled_reason_equals_ask_compose():
    from coordinator_core.ops.dispatch_emit import ask_compose

    assert halted_run.NO_RUN_TOKEN_COMMIT_REASON == ask_compose.NO_RUN_TOKEN_COMMIT_REASON


def _spine(rows: str) -> str:
    return f"---\ntitle: t\n---\n\n## Tasks\n\n```yaml plan-tasks\n{rows}```\n"


GOOD = "- id: C1\n  title: a\n  disposition: coded\n  disposition_ref: abc1234\n"


@pytest.mark.parametrize(
    "body",
    [
        _spine(GOOD),
        _spine("- id: [unclosed\n"),
        _spine(GOOD + "- just a string\n"),
        None,
        b"\xff\xfe\x00bad",
    ],
    ids=["good", "malformed", "non-dict-row", "missing", "undecodable"],
)
def test_one_landing_loads_the_plan_once_with_the_unmemoised_answer(tmp_path, monkeypatch, body):
    plan = tmp_path / "plan.md"
    if isinstance(body, str):
        plan.write_text(body, encoding="utf-8")
    elif body is not None:
        plan.write_bytes(body)
    halted = {HALT_PLAN_FIELD: "plan.md"}
    expected = halted_record_request._coded_rows(tmp_path, halted)

    loads: list = []
    real = delivery_credit.coded_row_refs

    def counting(path, **kwargs):
        loads.append(path)
        return real(path, **kwargs)

    monkeypatch.setattr(delivery_credit, "coded_row_refs", counting)
    with call_io_scope.call_io_scope():
        first = halted_record_request._coded_rows(tmp_path, halted)
        first[0].add("mutated")
        second = halted_record_request._coded_rows(tmp_path, halted)

    assert second == expected
    # a raise is never cached and an unreadable plan has no key, so only an answered load of readable text is shared
    assert len(loads) == (2 if expected[1] or body is None else 1)
