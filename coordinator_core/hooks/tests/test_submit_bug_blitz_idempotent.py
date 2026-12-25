"""`hooks.submit_bug_blitz.evaluate`: an identical re-submit in one session reuses the unfired mint."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.bug_blitz.contract import FailingTest, ParseResult, TargetSpec
from coordinator_core.hooks import submit_bug_blitz as mod
from coordinator_core.ops.dispatch_emit import run_token

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

FIRST = "20261201T153422Z"
SECOND = "20261201T153428Z"
_FIXTURE_PROFILE = (
    Path(__file__).resolve().parents[2] / "ops" / "dispatch_emit" / "tests" / "fixtures" / "queue-profiles" / "fixture.yaml"
)
TESTS = (FailingTest(file="pkg/a.test.ts", name="a one", package="pkg", message="boom"),)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("CLAUDE_CODE_REMOTE", "CLAUDE_CODE_REMOTE_SESSION_ID", "CLAUDE_CODE_CONTAINER_ID",
                 "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_PLUGIN_ROOT", "DELIVERABLE_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    from coordinator_core import machine_resolver

    monkeypatch.setattr(
        machine_resolver, "registry_get", lambda key: str(tmp_path / "scratch") if key == "paths.scratch_root" else None
    )
    root = tmp_path / "repo"
    (root / "state" / "bug-backlog").mkdir(parents=True)
    git = root / ".git"
    (git / "objects").mkdir(parents=True)
    (git / "refs").mkdir()
    (git / "HEAD").write_text("ref: refs/heads/work/box/2026-12-01\n", encoding="utf-8")
    profiles = tmp_path / "queue-profiles"
    profiles.mkdir()
    (profiles / "bug.yaml").write_text(_FIXTURE_PROFILE.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(mod, "_profile_dir", lambda: str(profiles))
    return root


class _Mints:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def __call__(self, root: Path, run_id: str, tests: tuple, *, target_ref: str) -> list[str]:
        self.calls.append(run_id)
        return [f"TF-{len(self.calls)}"]


def _submit(root: Path, mints: _Mints, run_id: str, *, session: str = "sess-a", **args) -> dict:
    payload = {
        "tool_name": "Workflow",
        "tool_input": {"name": "coordinator:bug-blitz", "args": {"targets": "red-set", **args}},
        "session_id": session,
        "cwd": str(root),
    }
    return mod.evaluate(
        payload,
        resolve=lambda raw, r: TargetSpec(kind="dir", path=raw),
        parse=lambda spec: ParseResult(tests=TESTS),
        mint=mints,
        run_id=run_id,
    )


def _updated(env: dict) -> dict:
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow", env
    return env["hookSpecificOutput"]["updatedInput"]


def test_identical_resubmit_mints_once_and_returns_the_first_script(repo) -> None:
    mints = _Mints()
    first = _updated(_submit(repo, mints, FIRST))
    env = _submit(repo, mints, SECOND)
    second = _updated(env)

    assert mints.calls == [FIRST]
    assert second["scriptPath"] == first["scriptPath"]
    assert second["args"]["run_stamp"] == FIRST
    assert second["args"]["run_token"]
    assert f"reused run {FIRST}" in env["hookSpecificOutput"]["permissionDecisionReason"]
    assert not (repo / "state" / "scratch" / "bug-blitz" / SECOND).exists()


def test_a_resubmit_is_refused_while_the_first_runs_token_cannot_be_read(repo, monkeypatch) -> None:
    mints = _Mints()
    first = _updated(_submit(repo, mints, FIRST))
    record = run_token._record_path(repo, FIRST)
    before = record.read_bytes()

    def stalled(*a, **k):
        raise run_token.TokenUnreadable(record)

    with monkeypatch.context() as patched:
        patched.setattr(run_token, "mint", stalled)
        env = _submit(repo, mints, SECOND)
    hso = env["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny" and "could not be read" in json.dumps(env), env
    assert mints.calls == [FIRST] and record.read_bytes() == before
    assert _updated(_submit(repo, mints, SECOND))["scriptPath"] == first["scriptPath"]


def test_the_submit_key_is_on_disk_before_the_mint_and_before_emit(repo) -> None:
    run_dir = repo / "state" / "scratch" / "bug-blitz" / FIRST
    seen: dict = {}

    def mint(root, run_id, tests, *, target_ref):
        seen["at_mint"] = (run_dir / "submit-key.json").is_file()
        return ["TF-1"]

    def emit(params, root):
        seen["at_emit"] = (run_dir / "submit-key.json").is_file()
        raise RuntimeError("engine stalled")

    payload = {
        "tool_name": "Workflow",
        "tool_input": {"name": "coordinator:bug-blitz", "args": {"targets": "red-set"}},
        "session_id": "sess-a",
        "cwd": str(repo),
    }
    mod.evaluate(
        payload,
        resolve=lambda raw, r: TargetSpec(kind="dir", path=raw),
        parse=lambda spec: ParseResult(tests=TESTS),
        mint=mint,
        emit=emit,
        run_id=FIRST,
    )

    assert seen == {"at_mint": True, "at_emit": True}
    assert not list(run_dir.glob("submit-key.json.tmp"))


@pytest.mark.parametrize(
    "change",
    [
        {"session": "sess-b"},
        {"appetite": "standard"},
        {"limit": 3},
        {"budget_tokens": 5000},
        {"rulings": "ruled"},
    ],
)
def test_a_changed_submission_input_mints_afresh(repo, change: dict) -> None:
    mints = _Mints()
    _submit(repo, mints, FIRST)
    second = _updated(_submit(repo, mints, SECOND, **change))

    assert mints.calls == [FIRST, SECOND]
    assert second["args"]["run_stamp"] == SECOND


def test_a_fired_run_is_never_reused(repo) -> None:
    mints = _Mints()
    _submit(repo, mints, FIRST)
    run_token.discard(repo, FIRST)
    second = _updated(_submit(repo, mints, SECOND))

    assert mints.calls == [FIRST, SECOND]
    assert second["args"]["run_stamp"] == SECOND


def test_an_edited_targets_file_mints_afresh_and_an_unchanged_one_reuses(repo, tmp_path: Path) -> None:
    red_set = tmp_path / "red-set.txt"
    red_set.write_text("one\n", encoding="utf-8")
    mints = _Mints()
    _submit(repo, mints, FIRST, targets=str(red_set))
    reused = _updated(_submit(repo, mints, SECOND, targets=str(red_set)))
    assert mints.calls == [FIRST]
    assert reused["args"]["run_stamp"] == FIRST

    red_set.write_text("one\ntwo\n", encoding="utf-8")
    third = "20261201T153433Z"
    fresh = _updated(_submit(repo, mints, third, targets=str(red_set)))
    assert mints.calls == [FIRST, third]
    assert fresh["args"]["run_stamp"] == third


def test_an_edited_targets_directory_mints_afresh_and_an_unchanged_one_reuses(repo, tmp_path: Path) -> None:
    red_dir = tmp_path / "red-dir"
    red_dir.mkdir()
    (red_dir / "a.txt").write_text("one\n", encoding="utf-8")
    mints = _Mints()
    _submit(repo, mints, FIRST, targets=str(red_dir))
    reused = _updated(_submit(repo, mints, SECOND, targets=str(red_dir)))
    assert mints.calls == [FIRST]
    assert reused["args"]["run_stamp"] == FIRST

    (red_dir / "b.txt").write_text("two\n", encoding="utf-8")
    third = "20261201T153433Z"
    fresh = _updated(_submit(repo, mints, third, targets=str(red_dir)))
    assert mints.calls == [FIRST, third]
    assert fresh["args"]["run_stamp"] == third


def test_a_refused_submit_leaves_no_key_only_run_dir(repo) -> None:
    def refusing(root, run_id, tests, *, target_ref):
        raise RuntimeError("mint failed")

    env = _submit(repo, refusing, FIRST)
    assert env["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert not (repo / "state" / "scratch" / "bug-blitz" / FIRST).exists()


def test_concurrent_identical_submits_mint_once(repo) -> None:
    import threading
    import time

    calls: list[str] = []

    def slow_mint(root, run_id, tests, *, target_ref):
        calls.append(run_id)
        time.sleep(0.3)
        return ["TF-1"]

    results: list[dict] = []

    def go(run_id: str) -> None:
        results.append(_submit(repo, slow_mint, run_id))

    threads = [threading.Thread(target=go, args=(rid,)) for rid in (FIRST, SECOND)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(calls) == 1
    assert {_updated(r)["args"]["run_stamp"] for r in results} == {calls[0]}


def test_a_mint_slower_than_the_lock_wait_proceeds_unlocked_and_mints_twice(repo, monkeypatch) -> None:
    import threading
    import time

    monkeypatch.setattr(mod, "_LOCK_WAIT_SECONDS", 0.1)
    calls: list[str] = []

    def slow_mint(root, run_id, tests, *, target_ref):
        calls.append(run_id)
        time.sleep(0.6)
        return [f"TF-{len(calls)}"]

    results: list[dict] = []

    def go(run_id: str) -> None:
        results.append(_submit(repo, slow_mint, run_id))

    threads = [threading.Thread(target=go, args=(rid,)) for rid in (FIRST, SECOND)]
    for t in threads:
        t.start()
        time.sleep(0.05)
    for t in threads:
        t.join()

    assert sorted(calls) == [FIRST, SECOND]
    assert all(r["hookSpecificOutput"]["permissionDecision"] == "allow" for r in results)


def test_a_same_stamp_deny_keeps_the_earlier_submits_key(repo) -> None:
    mints = _Mints()
    _updated(_submit(repo, mints, FIRST))

    def refusing(root, run_id, tests, *, target_ref):
        raise RuntimeError("mint failed")

    env = _submit(repo, refusing, FIRST, limit=3)
    assert env["hookSpecificOutput"]["permissionDecision"] == "deny"
    again = _updated(_submit(repo, mints, SECOND))
    assert mints.calls == [FIRST]
    assert again["args"]["run_stamp"] == FIRST


def test_a_resubmit_after_a_cut_off_before_the_token_reuses_the_rows(repo) -> None:
    """No run token exists yet, so the run itself is not reused; the row writer finds the open rows."""
    from coordinator_core.bug_blitz.mint import mint_tf_rows

    class CutOff(BaseException):
        pass

    minted: list[list[str]] = []

    def mint(root, run_id, tests, *, target_ref):
        minted.append(mint_tf_rows(root, run_id, tests, target_ref=target_ref))
        return minted[-1]

    def emit(params, root):
        raise CutOff

    payload = {
        "tool_name": "Workflow",
        "tool_input": {"name": "coordinator:bug-blitz", "args": {"targets": "red-set"}},
        "session_id": "sess-a",
        "cwd": str(repo),
    }
    for run_id in (FIRST, SECOND):
        with pytest.raises(CutOff):
            mod.evaluate(
                payload,
                resolve=lambda raw, r: TargetSpec(kind="dir", path=raw),
                parse=lambda spec: ParseResult(tests=TESTS),
                mint=mint,
                emit=emit,
                run_id=run_id,
            )

    assert len(minted) == 2 and minted[0] == minted[1]
    assert [p.stem for p in (repo / "state" / "bug-backlog").glob("*.yaml")] == minted[0]
