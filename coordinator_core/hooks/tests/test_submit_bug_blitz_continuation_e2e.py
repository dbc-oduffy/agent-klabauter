"""A bug blitz of 210 rows under max_agent_calls=200 works every minted row: `submit_bug_blitz.evaluate` at default
args with the real mint and the real emit, then the run-record close verb and the ask-spool drain over a stubbed
child fire, chained until no row is carried.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

from coordinator_core.ask_spool import drain
from coordinator_core.ask_spool import record as spool
from coordinator_core.backlog_grind_assemble import grind_rows
from coordinator_core.bug_blitz import continuation
from coordinator_core.bug_blitz.contract import SCRATCH_ROOT, FailingTest, ParseResult, TargetSpec, run_tag
from coordinator_core.hooks import submit_bug_blitz as mod
from coordinator_core.ops.workflow_fire import headless

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

PARENT = "20261129T172100Z"
CAP = 200
_FIXTURE_PROFILE = (
    Path(__file__).resolve().parents[2] / "ops" / "dispatch_emit" / "tests" / "fixtures" / "queue-profiles" / "fixture.yaml"
)


def _profile_text() -> str:
    """The fixture profile with one sweep appetite: batch 4, max_agent_calls=CAP, no token ceiling."""
    profile = yaml.safe_load(_FIXTURE_PROFILE.read_text(encoding="utf-8"))
    profile["appetite"] = {
        "sweep": {
            "where": [],
            "limit": None,
            "concurrency": 16,
            "extra_verification": True,
            "batch_size": {"default": 4},
            "triage_depth": {"default": "standard"},
            "window": 4,
            "max_agent_calls": CAP,
        }
    }
    return yaml.safe_dump(profile, sort_keys=False)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("CLAUDE_CODE_REMOTE", "CLAUDE_CODE_REMOTE_SESSION_ID", "CLAUDE_CODE_CONTAINER_ID",
                 "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_PLUGIN_ROOT", "DELIVERABLE_ID", "QUEUE_APPEND_OUTPUT_ROOT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    from coordinator_core import machine_resolver

    monkeypatch.setattr(
        machine_resolver, "registry_get", lambda key: str(tmp_path / "scratch") if key == "paths.scratch_root" else None
    )
    root = tmp_path / "repo"
    (root / "state" / "bug-backlog").mkdir(parents=True)
    git = root / ".git"
    (git / "objects").mkdir(parents=True)
    (git / "refs").mkdir()
    (git / "HEAD").write_text("ref: refs/heads/work/box/2026-11-29\n", encoding="utf-8")
    profiles = tmp_path / "queue-profiles"
    profiles.mkdir()
    (profiles / "bug.yaml").write_text(_profile_text(), encoding="utf-8")
    monkeypatch.setattr(mod, "_profile_dir", lambda: str(profiles))
    return root


class ChildFires:
    """Stands in for `headless.start`: records each child fire and answers a started run."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, script_path, **kwargs):
        self.calls.append({"script_path": script_path, **kwargs})
        return {"state": "running", "fire_id": f"fire-{len(self.calls)}"}


@pytest.fixture
def fires(monkeypatch: pytest.MonkeyPatch) -> ChildFires:
    stub = ChildFires()
    monkeypatch.setattr(headless, "start", stub)
    return stub


def _tests(n: int) -> tuple[FailingTest, ...]:
    return tuple(FailingTest(file=f"pkg/t{i:03d}.test.ts", name=f"n{i}", package="pkg", message="boom") for i in range(n))


def _submit(repo: Path, n: int) -> dict:
    tests = _tests(n)
    (repo / "pkg").mkdir(exist_ok=True)
    for test in tests:
        (repo / test.file).write_text("// red\n", encoding="utf-8")
    return mod.evaluate(
        {
            "tool_name": "Workflow",
            "tool_input": {"name": "coordinator:bug-blitz", "args": {"targets": "red-set"}},
            "session_id": "sess-blitz",
            "cwd": str(repo),
        },
        resolve=lambda raw, root: TargetSpec(kind="dir", path=raw),
        parse=lambda spec: ParseResult(tests=tests),
        run_id=PARENT,
    )


def _run_dir(repo: Path, stamp: str) -> Path:
    return repo / SCRATCH_ROOT / stamp


def _decisions(repo: Path, stamp: str) -> dict:
    return json.loads((_run_dir(repo, stamp) / mod.DECISIONS_FILE).read_text(encoding="utf-8"))


def _by_disposition(repo: Path, stamp: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for target in _decisions(repo, stamp)["targets"]:
        out.setdefault(target["disposition"], []).append(target["row_id"])
    return out


def _manifest_selection(repo: Path, stamp: str) -> tuple[list[str], list[str]]:
    """(admitted row ids, not-admitted row ids) as the emitted script's manifest literal names them."""
    script = (_run_dir(repo, stamp) / "bug-blitz.workflow.mjs")
    if not script.is_file():
        (script,) = sorted(_run_dir(repo, stamp).glob("*.mjs"))
    text = script.read_text(encoding="utf-8")
    start = text.index("{", text.index("const QUEUE_GRIND_MANIFEST"))
    manifest, _ = json.JSONDecoder().raw_decode(text[start:])
    admitted = [e["row_id"] for e in manifest["entries"]]
    return admitted, [e["row_id"] for e in manifest["not_admitted"]]


def _close_all_but(repo: Path, row_ids: list[str], keep_open: int) -> list[str]:
    """Close every row in `row_ids` except the first `keep_open`; returns the ones left open."""
    for row_id in row_ids[keep_open:]:
        path = repo / "state" / "bug-backlog" / f"{row_id}.yaml"
        row = yaml.safe_load(path.read_text(encoding="utf-8"))
        row["status"] = "closed"
        path.write_text(yaml.safe_dump(row, sort_keys=False), encoding="utf-8")
    return row_ids[:keep_open]


def _run_record(repo: Path, stamp: str, tmp_path: Path) -> None:
    record = tmp_path / f"{stamp}.record.json"
    record.write_text(
        json.dumps({"profile": "bug", "run_id": stamp, "counts": {}, "spend": {}, "handed_back": [], "halted": False}),
        encoding="utf-8",
    )
    code = grind_rows.cmd_run_record(
        ["--profile", "bug", "--run-id", stamp, "--record-file", str(record), "--repo-root", str(repo)]
    )
    assert code == 0


def _chain(repo: Path, fires: ChildFires, tmp_path: Path, n: int) -> list[dict]:
    """Submit `n` rows, then close each run and drain until no child fires; one summary per run in the chain."""
    env = _submit(repo, n)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow", env
    links: list[dict] = []
    stamp = PARENT
    while True:
        disp = _by_disposition(repo, stamp)
        admitted_ids, not_admitted_ids = _manifest_selection(repo, stamp)
        links.append(
            {
                "stamp": stamp,
                "rows": disp.get("row", []),
                "carried": disp.get("carried", []),
                "manifest_admitted": admitted_ids,
                "manifest_not_admitted": not_admitted_ids,
                "record": continuation.read_record(_run_dir(repo, stamp)),
                "minted": _decisions(repo, stamp)["minted"],
            }
        )
        before = len(fires.calls)
        _close_all_but(repo, disp.get("row", []), keep_open=3)
        _run_record(repo, stamp, tmp_path)
        drain.run(str(repo))
        if len(fires.calls) == before:
            return links
        assert len(fires.calls) == before + 1, "one parent run fires one child"
        stamp = fires.calls[-1]["run_id"]


def test_a_blitz_of_210_rows_under_cap_200_admits_72_and_carries_138(repo: Path) -> None:
    env = _submit(repo, 210)
    hso = env["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow", env
    rows = _by_disposition(repo, PARENT)
    assert {k: len(v) for k, v in rows.items()} == {"row": 72, "carried": 138}
    assert "138 rows carried to a continuation run" in hso["permissionDecisionReason"]
    record = continuation.read_record(_run_dir(repo, PARENT))
    assert record is not None
    assert record["carried_row_ids"] == rows["carried"]
    assert (record["parent_stamp"], record["run_tag"], record["depth"]) == (PARENT, run_tag(PARENT), 0)
    assert not set(rows["row"]) & set(rows["carried"])
    assert len(set(rows["row"]) | set(rows["carried"])) == 210
    admitted, not_admitted = _manifest_selection(repo, PARENT)
    assert (admitted, not_admitted) == (rows["row"], rows["carried"])
    assert not [t for t in _decisions(repo, PARENT)["targets"] if t["disposition"] == "dropped"]


def test_the_close_verb_spools_once_and_the_drain_fires_one_child_selecting_exactly_the_carried_rows(
    repo: Path, fires: ChildFires, tmp_path: Path
) -> None:
    _submit(repo, 210)
    rows = _by_disposition(repo, PARENT)
    still_open = _close_all_but(repo, rows["row"], keep_open=3)
    assert len(still_open) == 3

    _run_record(repo, PARENT, tmp_path)
    assert len(spool.list_pending(str(repo))) == 1
    assert fires.calls == []

    counts = drain.run(str(repo))
    assert counts["minted"] == 1 and counts["failed"] == 0
    (call,) = fires.calls
    child = call["run_id"]
    assert child != PARENT and call["args"]["run_stamp"] == child
    assert call["args"]["repo_root"] == repo.as_posix()

    admitted, not_admitted = _manifest_selection(repo, child)
    assert sorted(admitted + not_admitted) == sorted(rows["carried"])
    assert not set(admitted + not_admitted) & set(still_open), "an admitted row the parent left open is not selected again"
    assert _decisions(repo, child)["minted"] == [f"state/bug-backlog/{r}.yaml" for r in rows["carried"]]

    again = drain.run(str(repo))
    assert again["minted"] == 0 and len(fires.calls) == 1
    _run_record(repo, PARENT, tmp_path)
    drain.run(str(repo))
    assert len(fires.calls) == 1


def test_a_carry_past_the_cap_again_chains_and_every_minted_row_is_admitted_exactly_once(
    repo: Path, fires: ChildFires, tmp_path: Path
) -> None:
    links = _chain(repo, fires, tmp_path, 210)

    assert [len(link["rows"]) for link in links] == [72, 72, 66]
    assert [len(link["carried"]) for link in links] == [138, 66, 0]
    assert [link["record"] is not None for link in links] == [True, True, False]
    assert [link["record"]["depth"] for link in links[:2]] == [0, 1]
    assert {link["record"]["run_tag"] for link in links[:2]} == {run_tag(PARENT)}
    assert links[1]["manifest_admitted"] + links[1]["manifest_not_admitted"] == links[0]["carried"]
    assert links[2]["manifest_admitted"] == links[1]["carried"]
    admitted = [row for link in links for row in link["rows"]]
    assert sum(len(link["rows"]) for link in links) == 210
    assert len(set(admitted)) == 210
    assert len(fires.calls) == 2


def test_a_carry_that_fits_the_cap_fires_one_child_and_leaves_no_second_record(
    repo: Path, fires: ChildFires, tmp_path: Path
) -> None:
    links = _chain(repo, fires, tmp_path, 100)

    assert [len(link["rows"]) for link in links] == [72, 28]
    assert links[0]["record"] is not None and links[1]["record"] is None
    assert not (_run_dir(repo, links[1]["stamp"]) / continuation.CONTINUATION_FILE).exists()
    assert len(fires.calls) == 1


def test_a_blitz_with_nothing_past_the_cap_fires_nothing(repo: Path, fires: ChildFires, tmp_path: Path) -> None:
    links = _chain(repo, fires, tmp_path, 60)

    assert [len(link["rows"]) for link in links] == [60]
    assert links[0]["record"] is None
    assert spool.list_pending(str(repo)) == []
    assert fires.calls == []
    assert not re.search(r"carried", json.dumps(_decisions(repo, PARENT)["targets"]))
