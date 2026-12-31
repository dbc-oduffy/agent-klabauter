"""A merge ask owns only conflicted, overlapping and EM-named paths; a clean merge's incoming paths are never writes.

Run: python -m pytest coordinator_core/ops/dispatch_emit/tests/test_merge_ask_scope_overlap_only.py -q
`-k unit` is the merge_overlap_writes contract; `-k wired` drives dispatch.emit's ask path at default args.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops import sizing_intake_contract as contract
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import ask_compose, emit
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT
from coordinator_core.ops.dispatch_emit.merge_ask_scope import MergeOverlapEmpty, merge_overlap_writes
from coordinator_core.ops.dispatch_emit.op import _dispatch_emit

_CAP = 524288
_REL = "state/sizings/2026-12-15-merge-intake.yaml"
_N_INCOMING = 4000
_OVERLAP = ["src/shared/both_a.py", "src/shared/both_b.py", "src/shared/clash.py"]
_BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"


def _git(root: Path, *args: str) -> str:
    done = git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
         "-C", str(root), *args],
        capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return done.stdout.strip()


def _put(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _begin_merge(root: Path, tip: str) -> None:
    """Enter the merge-in-progress state with plumbing only: MERGE_HEAD names the incoming tip."""
    (root / ".git" / "MERGE_HEAD").write_text(tip + "\n", encoding="utf-8", newline="\n")


def _build_merging(tmp_path: Path, n_incoming: int) -> dict:
    """A repo whose HEAD and incoming branch both edit three shared paths (two apart, one on the same line),
    where the incoming branch also adds `n_incoming` clean paths and HEAD alone edits `src/local_only.py`."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _put(root, "src/shared/both_a.py", "".join(f"a{i}\n" for i in range(20)))
    _put(root, "src/shared/both_b.py", "".join(f"b{i}\n" for i in range(20)))
    _put(root, "src/shared/clash.py", "line\n")
    _put(root, "src/local_only.py", "x\n")
    _put(root, "src/incoming_only.py", "y\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    _git(root, "checkout", "-q", "-b", "incoming")
    for rel, text in (
        ("src/shared/both_a.py", "THEIRS\n" + "".join(f"a{i}\n" for i in range(1, 20))),
        ("src/shared/both_b.py", "THEIRS\n" + "".join(f"b{i}\n" for i in range(1, 20))),
        ("src/shared/clash.py", "theirs\n"),
        ("src/incoming_only.py", "y2\n"),
    ):
        _put(root, rel, text)
    clean = [f"vendor/pkg_{i // 100:03d}/module_{i:05d}/generated_asset_{i:05d}.txt" for i in range(n_incoming)]
    for rel in clean:
        _put(root, rel, "g\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "incoming")
    tip = _git(root, "rev-parse", "HEAD")
    _git(root, "checkout", "-q", "main")
    _put(root, "src/shared/both_a.py", "".join(f"a{i}\n" for i in range(19)) + "OURS\n")
    _put(root, "src/shared/both_b.py", "".join(f"b{i}\n" for i in range(19)) + "OURS\n")
    _put(root, "src/shared/clash.py", "ours\n")
    _put(root, "src/local_only.py", "x2\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "ours")
    _begin_merge(root, tip)
    incoming = [*clean, "src/incoming_only.py", *_OVERLAP]
    return {"root": root, "tip": tip, "incoming": incoming, "clean": clean}


@pytest.fixture
def merging(tmp_path: Path) -> dict:
    return _build_merging(tmp_path, 40)


@pytest.fixture
def merging_at_scale(tmp_path: Path) -> dict:
    return _build_merging(tmp_path, _N_INCOMING)


def test_unit_no_merge_in_progress_returns_writes_unchanged(tmp_path: Path) -> None:
    root = tmp_path / "plain"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    assert merge_overlap_writes(root, ["a.py", "b/c.py"], ["z.py"]) == ["a.py", "b/c.py"]


def test_unit_overlap_and_em_named_survive_clean_incoming_paths_drop(merging: dict) -> None:
    writes = [*merging["incoming"], "src/local_only.py"]
    got = merge_overlap_writes(merging["root"], writes, em_named=["notes/em.md"])
    assert got == [*_OVERLAP, "src/local_only.py", "notes/em.md"]


def test_unit_a_path_only_ours_changed_is_kept(merging: dict) -> None:
    assert "src/local_only.py" in merge_overlap_writes(merging["root"], ["src/local_only.py", *merging["clean"][:5]], ["k"])


def test_unit_a_conflicted_path_is_kept_and_a_clean_one_dropped(merging: dict) -> None:
    got = merge_overlap_writes(merging["root"], ["src/shared/clash.py", "src/incoming_only.py"], ["k"])
    assert got == ["src/shared/clash.py", "k"]


def test_unit_em_named_is_deduplicated_against_writes(merging: dict) -> None:
    got = merge_overlap_writes(merging["root"], ["src/shared/clash.py"], ["src/shared/clash.py", "k", "k"])
    assert got == ["src/shared/clash.py", "k"]


def test_unit_nothing_left_refuses_with_a_typed_reason(merging: dict) -> None:
    with pytest.raises(MergeOverlapEmpty):
        merge_overlap_writes(merging["root"], merging["clean"][:10])
    with pytest.raises(MergeOverlapEmpty):
        merge_overlap_writes(merging["root"], [])


def test_unit_git_spawns_are_a_constant_not_a_function_of_path_count(merging: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import merge_ask_scope

    calls: list = []
    real = merge_ask_scope.run_git
    monkeypatch.setattr(merge_ask_scope, "run_git", lambda *a, **k: calls.append(a) or real(*a, **k))
    merge_overlap_writes(merging["root"], merging["incoming"], ["k"])
    assert len(calls) == 4


def _put_intake(root: Path) -> None:
    doc = contract.intake_record(name="intake", turn={"text": "resolve the merge", "turn": 1}, today="2026-12-15")
    path = root / _REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")


def _declared_writes(script: str) -> list[str]:
    """The writes the composed script carries for the run: every non-empty string-array literal naming a src/ path
    (the composer mangles identifiers, so the list is found by content), which must all agree."""
    lists = {
        json.dumps(json.loads(m.group(0)))
        for m in re.finditer(r'\[\s*"[^"\]]+"(?:\s*,\s*"[^"\]]+")*\s*\]', script)
        if "src/" in m.group(0)
    }
    assert len(lists) == 1, f"the script carries {len(lists)} distinct writes lists"
    return json.loads(next(iter(lists)))


def test_wired_default_ask_over_a_merge_declares_only_the_overlap_under_the_cap(
    merging_at_scale: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = merging_at_scale["root"]
    _put_intake(root)
    monkeypatch.chdir(root)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: _BLITZ)
    writes = list(merging_at_scale["incoming"])
    params = {"sizing_path": _REL, "repo_root": str(root), "writes": writes}
    try:
        _dispatch_emit(params, repo_root=root)
    except Exception as exc:  # noqa: BLE001 - the base failure is the over-cap refusal, reported as the assertion
        pytest.fail(f"ask emit refused at {len(writes)} writes: {type(exc).__name__}: {str(exc)[:300]}")
    (script_path,) = sorted((root / RUN_DIR_ROOT).glob("*.workflow.mjs"))
    size = script_path.stat().st_size
    declared = _declared_writes(script_path.read_text(encoding="utf-8"))
    assert size <= emit._WORKFLOW_SCRIPT_BYTE_CAP == _CAP, f"script is {size} bytes, over the {_CAP}-byte cap"
    assert sorted(declared) == sorted(_OVERLAP), f"{len(declared)} declared writes"
