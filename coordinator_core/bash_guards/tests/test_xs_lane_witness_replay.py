"""The five xs-lane-shell-write witnesses, replayed through the Bash door's evaluator
(`dispatch.evaluate_payload_json` at default arguments) with a stale, unfired foreign sizing read-touched
in the session record. No witness is denied or cites that sizing; a product write names its target; an
irreversible-class deny_registry write still denies. Each case prints one verdict line (run with -s)."""

from __future__ import annotations

import datetime as dt
import json
import tempfile
from pathlib import Path

import pytest

from coordinator_core import temp_layout
from coordinator_core.bash_guards import dispatch
from coordinator_core.bash_guards.tests.test_guard_xs_lane_shell_write import _make_repo
from coordinator_core.hooks import _em_post_fire
from coordinator_core.hooks import _em_write_budget as hook
from coordinator_core.lifecycle import git_common_dir
from coordinator_core.session import touch_record
from coordinator_core.session_hub_path import session_dir_for

SID = "sess-xs-witness-replay"
DAY = "2026-12-08"
STALE = "state/sizings/2026-12-06-scorecard-05.yaml"
OWN = f"state/sizings/2026-12/{DAY}-own-aaaaaa.yaml"
PEER_MSG = "ping the peer about the receipt"


def _epoch(hour: int) -> float:
    y, m, d = (int(p) for p in DAY.split("-"))
    return dt.datetime(y, m, d, hour, tzinfo=dt.timezone.utc).timestamp()


def _touch(root: Path, rel: str, hour: int = 12) -> None:
    sink = session_dir_for(git_common_dir(root), SID) / touch_record.RECORD_FILENAME
    touch_record.append_event(
        sink, session_id=SID, agent_id=None, verb=touch_record.VERB_TOUCH, path=rel, timestamp=_epoch(hour), name=None
    )


def _sizing(root: Path, rel: str) -> None:
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text("route: s\n")


@pytest.fixture
def door(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    sys_tmp = tmp_path / "sys-tmp"
    sys_tmp.mkdir()
    scratchpad = tmp_path / "scratchpad"
    scratchpad.mkdir()
    (scratchpad / "rli").mkdir()
    (scratchpad / "rli" / "receipt.json").write_text(json.dumps({"write_ok": True}))
    registry = tmp_path / "registry"
    registry.mkdir()
    (registry / "registry.local.toml").write_text('[policy]\np4_no_submit = ["witness-depot"]\n', encoding="utf-8")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry))
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(sys_tmp))
    monkeypatch.setattr(temp_layout, "scratch_root", lambda *a, **k: scratchpad)
    monkeypatch.setattr(hook, "_is_bootstrap_or_out_of_repo", lambda file_path: False)
    monkeypatch.setattr(hook, "_session_sizing_state", lambda payload, sid: (True, False))
    monkeypatch.setattr(_em_post_fire, "pm_directed_hand_work", lambda sid, cwd=None: False)
    monkeypatch.setattr(_em_post_fire, "hand_work_admitted", lambda root, sid, cwd=None: False)
    root, _sha = _make_repo(tmp_path, {"a.py": "x\n"})
    (root / "src").mkdir()
    (root / "scratch").mkdir()
    _sizing(root, STALE)
    _touch(root, "docs/notes.md", hour=10)
    _touch(root, STALE, hour=11)
    return {"root": root, "scratchpad": scratchpad}


def _run(door: dict, cmd: str, cwd: Path | None = None):
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": cmd},
        "session_id": SID,
        "cwd": str(cwd or door["root"]),
    }
    return dispatch.evaluate_payload_json(json.dumps(payload))


def _text(result) -> str:
    return json.dumps(result, default=repr, sort_keys=True)


def _is_deny(result) -> bool:
    items = result if isinstance(result, list) else [result]
    for item in items:
        if item is None:
            continue
        if getattr(item, "verdict_kind", None) == "deny":
            return True
        inner = item.get("hookSpecificOutput", item) if isinstance(item, dict) else {}
        if isinstance(inner, dict) and inner.get("permissionDecision") == "deny":
            return True
    return False


def _verdict(label: str, result) -> str:
    kind = "deny" if _is_deny(result) else ("none" if result is None else "advisory")
    line = f"VERDICT {label:<12} {kind}"
    print(line)
    return line


def _witnesses(door: dict) -> dict:
    pad = door["scratchpad"]
    return {
        "A": (
            f"python3.13 -c \"import json; d = json.load(open('{pad}/rli/receipt.json')); print(d['write_ok'])\"",
            pad / "rli",
        ),
        "B seg1": (f"unimatrix-send --to peer '{PEER_MSG}' | tail -1", None),
        "B seg2": ("cd example-retrieval-repo", None),
        "B seg3": ("git grep -n replay_lift -- project_rag_scripts/replay_lift.py | head -5", None),
        "B combined": (
            f"unimatrix-send --to peer '{PEER_MSG}' | tail -1; cd example-retrieval-repo && "
            "git grep -n replay_lift -- project_rag_scripts/replay_lift.py | head -5",
            None,
        ),
        "3": ('coordinator-invoke workflow.revise "$(cat scratch/revise.json)"', None),
        "4": ('cat > scratch/revise.json <<EOF\n{"run_id": "r"}\nEOF', None),
        "5": (f"python3 -c \"open('{pad}/ab/out.txt', 'w').write('1')\"", None),
    }


@pytest.mark.parametrize("label", ["A", "B seg1", "B seg2", "B seg3", "B combined", "3", "4", "5"])
def test_a_witness_is_never_denied_and_never_cites_the_stale_sizing(door: dict, label: str) -> None:
    cmd, cwd = _witnesses(door)[label]
    result = _run(door, cmd, cwd)
    _verdict(label, result)
    assert not _is_deny(result), _text(result)
    assert "scorecard-05" not in _text(result)


def test_a_product_write_in_an_unfired_s_session_is_warned_about_naming_its_target(
    door: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_em_post_fire, "prefire_active", lambda *a, **k: False)
    root = door["root"]
    _sizing(root, OWN)
    _touch(root, OWN, hour=13)
    result = _run(door, "cat > src/mod.py <<'EOF'\nx = 1\nEOF")
    _verdict("product", result)
    assert result is not None and not _is_deny(result), _text(result)
    text = _text(result)
    assert "Judged write: src/mod.py" in text and "its engine run has not fired" in text
    assert "scorecard-05" not in text


def test_an_irreversible_class_write_is_still_denied(door: dict) -> None:
    from coordinator_core.deny_registry import GUARD_DENY_CLASS, IRREVERSIBLE_EXTERNAL

    assert GUARD_DENY_CLASS["block-perforce-submit"] == IRREVERSIBLE_EXTERNAL
    result = _run(door, "p4 submit -d witness-probe")
    _verdict("irreversible", result)
    assert _is_deny(result), _text(result)
