"""A recompose that restages a body publishes it with its manifest entry, so `verify` never sees them disagree."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_staged_prompts as asp
from coordinator_core.ops.dispatch_emit.op import _write_staged_prompt


@pytest.fixture(autouse=True)
def _no_settle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(asp, "_settle", lambda: None)


def _manifest(record: Path) -> dict[str, str]:
    return json.loads((record / asp.PROMPTS_DIR / asp.MANIFEST_FILE).read_text(encoding="utf-8"))


def test_a_recompose_restaging_review_bodies_leaves_verify_passing(tmp_path: Path) -> None:
    prompts = tmp_path / asp.PROMPTS_DIR
    asp.publish_bodies(prompts, {"review-reverify": "first reverify", "review-wave": "first wave", "p-aa": "leg"})
    asp.verify(tmp_path)

    asp.publish_bodies(prompts, {"review-reverify": "second reverify", "review-wave": "second wave"}, _write_staged_prompt)

    asp.verify(tmp_path)
    manifest = _manifest(tmp_path)
    assert manifest["review-reverify"] == asp.body_sha256("second reverify")
    assert manifest["review-wave"] == asp.body_sha256("second wave")
    assert manifest["p-aa"] == asp.body_sha256("leg"), "an untouched body keeps its entry"


def test_a_body_changed_without_a_manifest_update_is_still_refused(tmp_path: Path) -> None:
    prompts = tmp_path / asp.PROMPTS_DIR
    asp.publish_bodies(prompts, {"review-reverify": "body"})
    (prompts / "review-reverify.md").write_bytes(b"rewritten behind the manifest")
    with pytest.raises(asp.StagedBodyRefused) as exc:
        asp.verify(tmp_path)
    assert (exc.value.name, exc.value.kind) == ("review-reverify", "changed")


def test_a_prior_entry_whose_body_no_longer_hashes_is_dropped_not_kept(tmp_path: Path) -> None:
    prompts = tmp_path / asp.PROMPTS_DIR
    asp.publish_bodies(prompts, {"stale": "one", "gone": "two", "kept": "three"})
    (prompts / "stale.md").write_bytes(b"drifted")
    (prompts / "gone.md").unlink()

    asp.publish_bodies(prompts, {"fresh": "four"})

    assert set(_manifest(tmp_path)) == {"kept", "fresh"}
    asp.verify(tmp_path)


def _paused_publish(prompts: Path, bodies: dict[str, str]):
    """Start `publish_bodies` in a thread whose write hook parks after the last body, before the manifest replace."""
    from coordinator_core.atomic_replace import atomic_write_bytes

    parked, release = threading.Event(), threading.Event()
    last = f"{list(bodies)[-1]}.md"

    def write(path, data: bytes) -> None:
        atomic_write_bytes(path, data)
        if Path(path).name == last:
            parked.set()
            assert release.wait(10)

    thread = threading.Thread(target=asp.publish_bodies, args=(prompts, bodies, write))
    thread.start()
    assert parked.wait(10)
    return thread, release


def _cli_verify(record: Path) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "coordinator_core.ops.dispatch_emit.ask_staged_prompts", "verify", str(record)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=Path(asp.__file__).resolve().parents[3],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def test_cli_verify_during_a_paused_republish_blocks_then_passes(tmp_path: Path) -> None:
    prompts = tmp_path / asp.PROMPTS_DIR
    asp.publish_bodies(prompts, {"review-a": "old a", "review-b": "old b"})
    thread, release = _paused_publish(prompts, {"review-a": "new a", "review-b": "new b"})
    proc = _cli_verify(tmp_path)
    threading.Timer(0.15, release.set).start()
    out, err = proc.communicate(timeout=30)
    thread.join(10)
    assert (proc.returncode, out.strip()) == (0, "verify: ok"), err
    asp.verify(tmp_path)


def test_in_process_verify_waits_for_the_publisher_instead_of_refusing(tmp_path: Path) -> None:
    prompts = tmp_path / asp.PROMPTS_DIR
    asp.publish_bodies(prompts, {"review-a": "old a"})
    thread, release = _paused_publish(prompts, {"review-a": "new a"})
    result: list[BaseException | None] = []

    def run() -> None:
        try:
            asp.verify(tmp_path)
            result.append(None)
        except BaseException as exc:  # noqa: BLE001 - captured for the assertion
            result.append(exc)

    reader = threading.Thread(target=run)
    reader.start()
    time.sleep(0.1)
    assert reader.is_alive() and not result, "verify must wait while the publish holds the lock"
    release.set()
    reader.join(10)
    thread.join(10)
    assert result == [None]


def test_verify_falls_back_to_the_settle_path_when_the_lock_times_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(asp, "PUBLISH_LOCK_TIMEOUT_S", 0.05)
    prompts = tmp_path / asp.PROMPTS_DIR
    asp.publish_bodies(prompts, {"review-a": "old a"})
    thread, release = _paused_publish(prompts, {"review-a": "new a"})
    try:
        with pytest.raises(asp.StagedBodyRefused):
            asp.verify(tmp_path)
    finally:
        release.set()
        thread.join(10)
    asp.verify(tmp_path)


def test_cli_verify_of_a_tampered_body_exits_1_with_the_refusal(tmp_path: Path) -> None:
    prompts = tmp_path / asp.PROMPTS_DIR
    asp.publish_bodies(prompts, {"review-a": "body a"})
    (prompts / "review-a.md").write_bytes(b"tampered")
    proc = _cli_verify(tmp_path)
    out, err = proc.communicate(timeout=30)
    assert proc.returncode == 1
    assert "StagedBodyRefused: staged body 'review-a' is changed" in err


def test_an_unreadable_prior_manifest_is_replaced_by_the_published_one(tmp_path: Path) -> None:
    prompts = tmp_path / asp.PROMPTS_DIR
    asp.publish_bodies(prompts, {"a": "body a"})
    (prompts / asp.MANIFEST_FILE).write_bytes(b"{half")
    asp.publish_bodies(prompts, {"b": "body b"})
    assert set(_manifest(tmp_path)) == {"b"}
