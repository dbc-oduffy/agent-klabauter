"""Agent-Klabauter source under coordinator/bin and coordinator_core holds no more mirror-only tokens than origin/main did."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from coordinator_core.percolate import mirror_restore

_REPO = Path(__file__).resolve().parents[2]
_BASELINE = Path(__file__).with_name("_mirror_token_baseline.json")
_SCOPE = ("coordinator/bin", "coordinator_core")
_RECOVER = "python coordinator/bin/restore-mirror-tokens.py --apply --paths {rel}"


def _tracked_py() -> "list[str]":
    out = subprocess.run(
        ["git", "-C", str(_REPO), "ls-files", "-z", "--", *_SCOPE],
        capture_output=True, text=True, encoding="utf-8", check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout
    return sorted(p for p in out.split("\0") if p.endswith(".py") and p not in mirror_restore.MIRROR_NAME_EXEMPT)


def test_no_source_file_holds_more_mirror_only_tokens_than_its_baseline():
    baseline = json.loads(_BASELINE.read_text(encoding="utf-8"))["files"]
    offences: "list[str]" = []
    for rel in _tracked_py():
        path = _REPO / rel
        if not path.is_file():
            continue
        try:
            text = path.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            continue
        held, allowed = len(mirror_restore.mirror_only_tokens(text)), baseline.get(rel, 0)
        if held > allowed:
            offences.append(f"{rel}: {held} mirror-only tokens, baseline {allowed}; recover: {_RECOVER.format(rel=rel)}")
    assert offences == [], "\n".join(offences)


def test_exemption_list_is_the_one_mirror_restore_owns():
    assert mirror_restore.MIRROR_NAME_EXEMPT
    for rel in mirror_restore.MIRROR_NAME_EXEMPT:
        assert (_REPO / rel).is_file(), f"{rel} is exempt but missing"
