"""Write-tool parity with the xs-lane shell-write verdict: a coordinator EM that has not fired an
engine-ask meets the same pre-engine-ask verdict (engine-ask remedy; a deny on the 4th consecutive
counted code write) whether it writes a product path with Bash or with Edit/Write/MultiEdit/NotebookEdit.
Entry points: the xs-lane shell-write guard for Bash and `nudge_em_code_dispatch.op` for the write door."""

from __future__ import annotations

import hashlib
import tempfile
import zlib
from pathlib import Path

import pytest

import coordinator_core.machine_profile as mp
from coordinator_core.bash_guards import dispatch as bash_dispatch
from coordinator_core.hooks import _em_post_fire
from coordinator_core.hooks import _em_write_budget as leaf
from coordinator_core.hooks import nudge_em_code_dispatch as door

SID = "sess-xs-edit-parity"
REMEDY = "coordinator:engine-ask"
_BODY = "".join(f"rewritten{i} = compute(a, b, c)\n" for i in range(40))


def _obj(git: Path, kind: str, payload: bytes) -> str:
    raw = f"{kind} {len(payload)}".encode() + b"\0" + payload
    sha = hashlib.sha1(raw).hexdigest()
    path = git / "objects" / sha[:2] / sha[2:]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(zlib.compress(raw))
    return sha


def _make_repo(tmp_path: Path, files: dict) -> Path:
    """A loose-object git repo with one commit, so the lane has a HEAD to open at."""
    root = tmp_path / "repo"
    git = root / ".git"
    (git / "objects").mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    body = b""
    for name, text in sorted(files.items()):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
        body += b"100644 " + name.encode() + b"\0" + bytes.fromhex(_obj(git, "blob", text.encode()))
    tree = _obj(git, "tree", body)
    sha = _obj(git, "commit", f"tree {tree}\nauthor a <a@b> 0 +0000\ncommitter a <a@b> 0 +0000\n\nm\n".encode())
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "refs" / "heads" / "main").write_text(sha + "\n")
    return root


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    sys_tmp = tmp_path / "sys-tmp"
    sys_tmp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(sys_tmp))
    for mod in (door, leaf):
        monkeypatch.setattr(mod, "_is_bootstrap_or_out_of_repo", lambda file_path: False)
        monkeypatch.setattr(mod, "_session_sizing_state", lambda payload, sid: (False, False))
    monkeypatch.setattr(leaf, "_outside_session_repo", lambda payload, file_path: False)
    monkeypatch.setattr(_em_post_fire, "pm_directed_hand_work", lambda sid, cwd=None: False)
    monkeypatch.setattr(mp, "guard_level", lambda name: "strict")
    return _make_repo(tmp_path, {"pkg/audit.py": "".join(f"line{i}\n" for i in range(60))})


def _write_payload(root: Path, tool: str, **extra) -> dict:
    target = str(root / "pkg" / "audit.py")
    inputs = {
        "Edit": {"file_path": target, "old_string": "line1\n", "new_string": _BODY},
        "Write": {"file_path": target, "content": _BODY},
        "MultiEdit": {"file_path": target, "edits": [{"old_string": "line1\n", "new_string": _BODY}]},
        "NotebookEdit": {"notebook_path": str(root / "pkg" / "audit.ipynb"), "new_source": _BODY},
    }[tool]
    return {"tool_name": tool, "session_id": SID, "cwd": str(root), "tool_input": inputs, **extra}


def _bash_payload(root: Path, **extra) -> dict:
    cmd = f"cat > {(root / 'pkg' / 'audit.py').as_posix()} <<'EOF'\n{_BODY}EOF"
    return {"tool_name": "Bash", "session_id": SID, "cwd": str(root), "tool_input": {"command": cmd}, **extra}


def _bash_denies(root: Path, **extra) -> bool:
    payload = _bash_payload(root, **extra)
    record = bash_dispatch._xs_lane_shell_write_surface(payload["tool_input"]["command"], SID, str(root), payload)
    return getattr(record, "verdict_kind", None) == "deny"


def _edit_decision(payload: dict) -> str:
    out = ((door.op(payload) or {}).get("hookSpecificOutput")) or {}
    return "deny" if out.get("permissionDecision") == "deny" else "nag" if out.get("additionalContext") else "none"


TOOLS = ["Edit", "Write", "MultiEdit", "NotebookEdit"]


@pytest.fixture
def sized_unfired(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A session that minted a sizing whose engine run has not fired: the pre-engine-ask state in
    which the Bash guard nags about a product write on its first call."""
    sizing = "state/sizings/2026-12/x.yaml"
    for mod in (door, leaf):
        monkeypatch.setattr(mod, "_session_sizing_state", lambda payload, sid: (True, False))
    monkeypatch.setattr(leaf, "unfired_sizings", lambda payload, sid: ([sizing], [sizing]))
    return root


def test_a_nagged_bash_write_is_followed_by_a_nagged_edit_of_the_same_file_on_its_first_call(sized_unfired: Path) -> None:
    bash = _bash_payload(sized_unfired)
    record = bash_dispatch._xs_lane_shell_write_surface(bash["tool_input"]["command"], SID, str(sized_unfired), bash)
    assert record.verdict_kind == "advisory" and REMEDY in record.em_text
    payload = _write_payload(sized_unfired, "Edit")
    assert _edit_decision(payload) == "nag"
    assert REMEDY in door.op(payload)["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize("tool", TOOLS)
def test_every_write_tool_is_nagged_on_its_first_call_with_the_engine_ask_remedy(sized_unfired: Path, tool: str) -> None:
    payload = _write_payload(sized_unfired, tool)
    assert _edit_decision(payload) == "nag"
    assert REMEDY in door.op(payload)["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize("tool", TOOLS)
def test_an_unsized_session_gets_on_every_write_tool_the_verdict_bash_gets_for_the_same_write(root: Path, tool: str) -> None:
    for call in range(5):
        bash = _bash_denies(root)
        edit = _edit_decision(_write_payload(root, tool, session_id="sess-xs-edit-parity-2")) == "deny"
        assert edit == bash, f"call {call}: bash denied={bash}, {tool} denied={edit}"


@pytest.mark.parametrize("tool", TOOLS)
def test_a_subagent_write_tool_call_is_never_denied(sized_unfired: Path, tool: str) -> None:
    payload = _write_payload(sized_unfired, tool, agent_id="sub-1")
    assert [_edit_decision(payload) for _ in range(5)] == ["none"] * 5
    assert not any(_bash_denies(sized_unfired, agent_id="sub-1") for _ in range(5))


@pytest.mark.parametrize("tool", ["Edit", "Write"])
def test_a_prose_or_data_path_is_never_denied(sized_unfired: Path, tool: str) -> None:
    target = str(sized_unfired / "notes.md")
    payload = _write_payload(sized_unfired, tool)
    payload["tool_input"]["file_path"] = target
    assert _edit_decision(payload) == "none"


@pytest.mark.parametrize("tool", TOOLS)
def test_an_admitted_hand_write_is_not_denied_by_the_hard_verdict(
    sized_unfired: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    monkeypatch.setattr(_em_post_fire, "hand_work_admitted", lambda root, sid, cwd=None: True)
    assert not _bash_denies(sized_unfired)
    assert _edit_decision(_write_payload(sized_unfired, tool)) != "deny"
