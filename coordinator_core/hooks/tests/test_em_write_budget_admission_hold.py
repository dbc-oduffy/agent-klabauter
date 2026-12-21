"""An over-XS hand edit under a recorded admission hold, with a pending fire:false minted run: the guard
says the run is staged and demands no fire, leaves the note unconsumed, and the mint fires once after
release. Driven through the real Edit hook (`nudge_em_code_dispatch.op`)."""

from __future__ import annotations

import hashlib
import tempfile
import zlib
from datetime import datetime, timezone
from pathlib import Path

import pytest

import coordinator_core.machine_profile as mp
from coordinator_core import warp_fire
from coordinator_core.group_em import box_hold
from coordinator_core.hooks import _em_write_budget as leaf
from coordinator_core.hooks import nudge_em_code_dispatch as mod
from coordinator_core.session import xs_lane_budget as xb

SID = "sess-hold"
SCRIPT = "scratch/warp/run-x/deferred.js"


def _obj(git: Path, kind: str, payload: bytes) -> str:
    raw = f"{kind} {len(payload)}".encode() + b"\0" + payload
    sha = hashlib.sha1(raw).hexdigest()
    p = git / "objects" / sha[:2] / sha[2:]
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(zlib.compress(raw))
    return sha


def _make_repo(tmp_path: Path, files: dict) -> tuple[Path, str]:
    root = tmp_path / "repo"
    git = root / ".git"
    (git / "objects").mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    body = b""
    for name, text in sorted(files.items()):
        (root / name).write_text(text)
        body += b"100644 " + name.encode() + b"\0" + bytes.fromhex(_obj(git, "blob", text.encode()))
    tree = _obj(git, "tree", body)
    sha = _obj(git, "commit", f"tree {tree}\nauthor a <a@b> 0 +0000\ncommitter a <a@b> 0 +0000\n\nm\n".encode())
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "refs" / "heads" / "main").write_text(sha + "\n")
    return root, sha


@pytest.fixture
def env(tmp_path, monkeypatch):
    sys_tmp = tmp_path / "sys-tmp"
    sys_tmp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(sys_tmp))
    home = tmp_path / "settings-home"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    nag_dir = tmp_path / "nag"
    monkeypatch.setattr(warp_fire, "_counter_dir", lambda: nag_dir)
    for target in (mod, leaf):
        monkeypatch.setattr(target, "_is_bootstrap_or_out_of_repo", lambda file_path: False)
        monkeypatch.setattr(target, "_session_sizing_state", lambda payload, sid: (True, False))
    monkeypatch.setattr(mod, "resolve_mode", lambda key, sid: False)
    monkeypatch.setattr(mp, "guard_level", lambda name: "strict")
    root, sha = _make_repo(tmp_path, {"a.py": "".join(f"l{i}\n" for i in range(60))})
    assert xb.open_xs_lane(root, SID, sha)
    return root, home


def _over_xs_edit(root: Path) -> str:
    old = "".join(f"l{i}\n" for i in range(60))
    result = mod.op({
        "tool_name": "Edit",
        "session_id": SID,
        "cwd": str(root),
        "tool_input": {
            "file_path": str(root / "a.py"),
            "old_string": old,
            "new_string": "".join(f"n{i}\n" for i in range(60)),
        },
    })
    out = result["hookSpecificOutput"]
    assert out["permissionDecision"] == "allow" and result["guardLevel"] == "log"
    text = out["additionalContext"]
    assert "Sized S or larger" in text
    return text


def _minted_note(tmp_path: Path) -> Path:
    return tmp_path / "nag" / f"{warp_fire._safe_sid(SID)}.minted"


def test_hold_with_pending_mint_says_staged_and_demands_no_fire(env, tmp_path):
    root, home = env
    box_hold.set_hold("g-em", "machine-a drain", 600, directory=home / "state" / "group-em")
    warp_fire.note_minted(SID, SCRIPT)
    text = _over_xs_edit(root)
    assert "staged" in text and "hold lifts" in text
    assert "workflow.fire" not in text
    assert "firing its deferred script" not in text
    head = text.split("A gap in a fired run")[0]
    assert "Workflow(" not in text and "engine_ask.submit" not in head
    assert _minted_note(tmp_path).is_file()


def test_mint_fires_once_after_the_hold_is_released(env, tmp_path):
    root, home = env
    box_hold.set_hold("g-em", "machine-a drain", 600, directory=home / "state" / "group-em")
    warp_fire.note_minted(SID, SCRIPT)
    _over_xs_edit(root)
    first_during = warp_fire.nag_text(SID)
    assert "staged" in first_during and _minted_note(tmp_path).is_file()
    assert box_hold.clear_hold(None, directory=home / "state" / "group-em")
    fired = warp_fire.nag_text(SID)
    assert "workflow.fire" in fired and SCRIPT in fired
    assert not _minted_note(tmp_path).exists()
    assert "workflow.fire" not in warp_fire.nag_text(SID)


def test_no_hold_keeps_the_fire_demand(env, tmp_path):
    root, _ = env
    warp_fire.note_minted(SID, SCRIPT)
    text = _over_xs_edit(root)
    assert "staged" not in text
    assert "Workflow(" in text


def test_hold_without_a_pending_mint_keeps_the_fire_demand(env):
    root, home = env
    box_hold.set_hold("g-em", "machine-a drain", 600, directory=home / "state" / "group-em")
    text = _over_xs_edit(root)
    assert "staged" not in text
    assert "Workflow(" in text


def test_unreadable_hold_fails_open_to_the_fire_demand(env, monkeypatch):
    root, home = env
    box_hold.set_hold("g-em", "machine-a drain", 600, directory=home / "state" / "group-em")
    warp_fire.note_minted(SID, SCRIPT)

    def boom(*a, **k):
        raise RuntimeError("hold unreadable")

    monkeypatch.setattr(box_hold, "read_hold", boom)
    assert warp_fire.staged_pending(SID) is None
    text = _over_xs_edit(root)
    assert "staged" not in text
    assert "Workflow(" in text


def test_aged_note_stays_staged_while_the_hold_lives_and_fires_after_release(env, tmp_path):
    import os
    import time

    root, home = env
    box_hold.set_hold("g-em", "machine-a drain", 3600, directory=home / "state" / "group-em")
    warp_fire.note_minted(SID, SCRIPT)
    old = time.time() - warp_fire._MINTED_TTL_S - 100
    os.utime(_minted_note(tmp_path), (old, old))
    text = _over_xs_edit(root)
    assert "staged" in text and "Workflow(" not in text
    assert _minted_note(tmp_path).is_file()
    assert box_hold.clear_hold(None, directory=home / "state" / "group-em")
    fired = warp_fire.nag_text(SID)
    assert "workflow.fire" in fired and SCRIPT in fired


def test_aged_note_without_a_hold_is_still_dead(env, tmp_path):
    import os
    import time

    root, _ = env
    warp_fire.note_minted(SID, SCRIPT)
    old = time.time() - warp_fire._MINTED_TTL_S - 100
    os.utime(_minted_note(tmp_path), (old, old))
    assert warp_fire.staged_pending(SID) is None
    assert "staged" not in _over_xs_edit(root)


@pytest.mark.parametrize(
    "rel",
    [
        "state/sizings/x.yaml",
        f"state/sizings/{datetime.now(timezone.utc):%Y-%m}/{datetime.now(timezone.utc):%Y-%m-%d}-x.yaml",
    ],
)
def test_unfired_sizings_names_flat_and_month_layout_touched_sizings(env, rel):
    from coordinator_core.session import touch_record
    from coordinator_core.session_hub_path import session_dir_for

    root, _ = env
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text("status: open\n")
    sess = session_dir_for(root / ".git", SID)
    sess.mkdir(parents=True, exist_ok=True)
    touch_record.append_event(
        sess / "touch-record.jsonl",
        session_id=SID,
        agent_id=None,
        verb=touch_record.VERB_TOUCH,
        path=rel,
    )

    touched, unfired = leaf.unfired_sizings({"cwd": str(root)}, SID)

    assert touched == [rel]
    assert unfired == [rel]
