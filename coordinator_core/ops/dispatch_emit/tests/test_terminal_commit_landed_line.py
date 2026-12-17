"""A committed terminal-commit reply carries a ready ``landed`` line built by run_end_validation.landed_line."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from coordinator_core.ops.dispatch_emit import run_end_validation, run_token, terminal_commit
from coordinator_core.ops.dispatch_emit.tests.test_ledger_halt_commits_delivered_rows import (
    _REVIEWED,
    _SID,
    RUN,
    _verdict,
    repo,  # noqa: F401  (fixture)
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_SHA = "0123456789abcdef0123456789abcdef01234567"


def test_the_line_names_the_full_sha_the_manifest_targets_and_the_test_verdict() -> None:
    manifest = SimpleNamespace(test_targets=("tests/test_a.py", "tests/test_b.py::test_x"))
    line = terminal_commit.landed_reply_line(_SHA, manifest, {"status": "pass", "tests_run": 3})
    assert line == f"landed {_SHA}; verified by tests/test_a.py, tests/test_b.py::test_x (pass, 3 run)"
    assert line == run_end_validation.landed_line(_SHA, manifest.test_targets, "pass", 3)


@pytest.mark.parametrize("manifest", [None, SimpleNamespace(test_targets=())])
def test_no_manifest_or_no_targets_reads_no_test_ids_recorded(manifest) -> None:
    assert terminal_commit.landed_reply_line(_SHA, manifest, None) == f"landed {_SHA}; verified by: no test ids recorded"


def test_a_committed_reply_carries_the_landed_line(repo) -> None:  # noqa: F811
    token = run_token.mint(repo, RUN, "run.mjs")
    reply = terminal_commit._handler(
        {
            "script_path": "run.mjs", "incomplete_chunks": ["C9"], "inline_review": _REVIEWED, "session_id": _SID,
            "ledger_verdict": _verdict({"status": "met", "wired": True, "evidence": "verified"}), "run_id": RUN, "run_token": token,
        },
        repo_root=repo / ".git",
    )
    assert reply["committed"] is True, reply
    assert reply["landed"] == f"landed {reply['sha']}; verified by: no test ids recorded"


def test_a_committed_reply_lists_the_ask_named_deliverable_the_commit_wrote(repo) -> None:  # noqa: F811
    sizing = repo / "state/sizings/20260101-a.yaml"
    sizing.write_text(sizing.read_text(encoding="utf-8") + "writes:\n- DELIVERY.md\n", encoding="utf-8", newline="\n")
    (repo / "DELIVERY.md").write_text("delivered\n", encoding="utf-8", newline="\n")
    from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
    from coordinator_core.ops.dispatch_emit.tests.test_ledger_halt_commits_delivered_rows import DLV, PLAN

    request = CommitRequest(chunks=(ChunkCommit(id="C1", title="t", paths=("a.py", "DELIVERY.md")),), deliverable_id=DLV, plan_path=PLAN)
    marker = next(repo.rglob("commit-request.txt"))
    marker.write_text(render_marker(request) + "\n", encoding="utf-8", newline="\n")
    token = run_token.mint(repo, RUN, "run.mjs")
    reply = terminal_commit._handler(
        {
            "script_path": "run.mjs", "incomplete_chunks": ["C9"], "inline_review": _REVIEWED, "session_id": _SID,
            "ledger_verdict": _verdict({"status": "met", "wired": True, "evidence": "verified"}), "run_id": RUN, "run_token": token,
        },
        repo_root=repo / ".git",
    )
    assert reply["committed"] is True, reply
    assert reply["landed"].endswith("; deliverables: DELIVERY.md"), reply


_RUN_ID = "ask-20261211T000000-abc123"


def test_the_line_names_the_deliverables_after_the_test_evidence() -> None:
    manifest = SimpleNamespace(test_targets=("tests/test_a.py",))
    line = terminal_commit.landed_reply_line(_SHA, manifest, {"status": "pass", "tests_run": 3}, ["DELIVERY.md"])
    assert line == f"landed {_SHA}; verified by tests/test_a.py (pass, 3 run); deliverables: DELIVERY.md"


def test_deliverables_survive_when_the_targets_overflow_the_cap() -> None:
    targets = [f"tests/test_module_number_{i}.py" for i in range(12)]
    line = run_end_validation.landed_line(_SHA, targets, "pass", 9, ["DELIVERY.md", "CHANGELOG.md"])
    assert len(line) <= run_end_validation.LANDED_LINE_CAP
    assert line.startswith(f"landed {_SHA}; verified by tests/test_module_number_0.py")
    assert line.endswith("; deliverables: DELIVERY.md, CHANGELOG.md")
    assert "+" in line and "more" in line


def test_no_targets_still_names_the_deliverables() -> None:
    line = run_end_validation.landed_line(_SHA, (), None, None, ["DELIVERY.md"])
    assert line == f"landed {_SHA}; verified by: no test ids recorded; deliverables: DELIVERY.md"


def test_an_ask_named_deliverable_in_the_sizing_writes_is_listed_when_the_commit_wrote_it(tmp_path) -> None:
    (tmp_path / "sizing.yaml").write_text("writes:\n  - DELIVERY.md\n  - src/x.py\n", encoding="utf-8")
    ledger = SimpleNamespace(sizing_rel="sizing.yaml")
    assert terminal_commit.landed_deliverables(tmp_path, ledger, _RUN_ID, ["src/x.py", "DELIVERY.md"]) == ["DELIVERY.md"]
    assert terminal_commit.landed_deliverables(tmp_path, ledger, _RUN_ID, ["src/x.py"]) == []
    assert terminal_commit.landed_deliverables(tmp_path, SimpleNamespace(sizing_rel=None), _RUN_ID, ["DELIVERY.md"]) == []
    assert terminal_commit.landed_deliverables(tmp_path, None, _RUN_ID, ["DELIVERY.md"]) == []
