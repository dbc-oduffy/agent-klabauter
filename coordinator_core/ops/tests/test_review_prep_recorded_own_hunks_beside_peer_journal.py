"""review.prep keeps the run's blob-recorded hunks whole beside a peer journal that quotes some of their lines.

The run has no journal edit for the files; a kept blob is its only record. A peer's own journaled hunk stays out.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.git import git_objects
from coordinator_core.testing import git_setup
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.ops import review_prep as rp
from coordinator_core.ops import warp_run_deliverable
from coordinator_core.ops.dispatch_emit import (
    kept_work, own_edit_journal, own_edit_recover, run_token, run_write_prints,
)
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.review_mint.execute_review import _wave_prep_instruction
from coordinator_core.session import claim_index, liveness
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

RUN = "ask-20261222T100000-aaaaaa"
PEER = "ask-20261222T100001-bbbbbb"
SESSION = "sess-own"
HOOK = "pkg/hook.py"
CHECK = "pkg/tests/test_hook.py"

HEAD_HOOK = [
    "SEED_A = 1",
    "",
    "",
    "def is_novel(prompt):",
    "    return bool(prompt)",
    "",
    "",
    "def main(prompt):",
    "    if not prompt:",
    "        return 0",
    "    if not is_novel(prompt):",
    "        return 0",
    "    emit(prompt)",
    "    return 1",
    "",
    "",
    "TAIL_A = 1",
    "TAIL_B = 2",
    "TAIL_C = 3",
    "TAIL_D = 4",
]
HELPER = ["def names_free_skill(prompt):", "    return prompt.startswith('/free')", "", ""]
CALL = ["    if names_free_skill(prompt):", "        return 0"]
PEER_LINE = "TAIL_C = 'peer-owned'"
MERGED_PEER_LINE = "    record_peer_metric(prompt)"

HEAD_CHECK = ["def test_seed():", "    assert True", "", "", "def test_other():", "    return None"]
OWN_CHECK = ["", "", "def test_free_skill():", "    if not names_free_skill('/free'):", "        return 0"]


class _Found(dict):
    recorded_kind = None


def _text(lines: list) -> str:
    return "\n".join(lines) + "\n"


def _own_hook(extra_call: tuple = (), peer_line: bool = False) -> list:
    lines = list(HEAD_HOOK)
    at = lines.index("    emit(prompt)")
    lines[at:at] = [*CALL, *extra_call]
    at = lines.index("def main(prompt):")
    lines[at:at] = HELPER
    if peer_line:
        lines[lines.index("TAIL_C = 3")] = PEER_LINE
    return lines


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _put(repo: Path, rel: str, lines: list) -> None:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_bytes(_text(lines).encode("utf-8"))


def _init(repo: Path) -> None:
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    _git(repo, "config", "core.autocrlf", "false")
    _put(repo, HOOK, HEAD_HOOK)
    _put(repo, CHECK, HEAD_CHECK)
    _put(repo, "docs/plans/p.md", ["---", "plan_id: pln-test-1", "---", "", "# p"])
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")


def _record(repo: Path, files: dict) -> None:
    """The run declares ``files`` and keeps a blob of each; no journal edit."""
    common = resolve_git_common_dir(repo)
    rdir = record_dir(repo, RUN)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "manifest.json").write_text(json.dumps({"review_declared_paths": sorted(files)}), encoding="utf-8")
    shas = {p: git_objects.write_object(common, b"blob", _text(v).encode("utf-8")) for p, v in files.items()}
    assert kept_work.write(rdir, {"C1": {"paths": shas}}, None) is not None


def _peer_edits(repo: Path, path: str, old: str, new: str) -> None:
    rdir = record_dir(repo, PEER)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "manifest.json").write_text(json.dumps({"review_declared_paths": [HOOK, CHECK]}), encoding="utf-8")
    # An unlanded delta of the peer's own, absent from the tree: its record names both files.
    common = resolve_git_common_dir(repo)
    base = _git(repo, "rev-parse", "HEAD").strip()
    blobs = {
        p: git_objects.write_object(common, b"blob", _text([*lines, "PEER_ELSEWHERE = 1"]).encode("utf-8"))
        for p, lines in ((HOOK, HEAD_HOOK), (CHECK, HEAD_CHECK))
    }
    (rdir / "touched-blobs.json").write_text(
        json.dumps({p: {"base": base, "run": sha} for p, sha in blobs.items()}), encoding="utf-8"
    )
    own_edit_journal.append(rdir, path, own_edit_journal.KIND_EDIT, old, new, run_id=PEER)


def _stale_peer(repo: Path) -> None:
    """An older edit, already in HEAD, whose text holds the call's common line."""
    for path in (HOOK, CHECK):
        _peer_edits(
            repo, path, "    if not prompt:\n",
            "    if not prompt:\n        return 0\n    if not is_novel(prompt):\n",
        )


def _declare(repo: Path, *paths: str) -> None:
    """The run declares ``paths`` and records nothing else: no journal edit, no blob."""
    rdir = record_dir(repo, RUN)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "manifest.json").write_text(json.dumps({"review_declared_paths": sorted(paths)}), encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _init(tmp_path)
    monkeypatch.setattr(claim_index, "lookup", lambda paths, **kw: _Found({p: [] for p in paths}))
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: False)
    monkeypatch.setattr(liveness, "session_abandoned", lambda sid, cwd=None: False)
    monkeypatch.setattr(warp_run_deliverable, "live_run_write_claims", lambda *a, **kw: {})
    monkeypatch.setattr(run_token, "is_live", lambda root, rid: False)
    return tmp_path


def _params(repo: Path) -> dict:
    return {
        "run_id": RUN, "base": _git(repo, "rev-parse", "HEAD").strip(), "worktree": True,
        "plan_path": "docs/plans/p.md", "session_id": SESSION,
    }


def _tree_bytes(repo: Path) -> tuple:
    return (repo / HOOK).read_bytes(), (repo / CHECK).read_bytes()


def _prep(repo: Path) -> dict:
    before = _tree_bytes(repo)
    reply = rp._handler(_params(repo), repo)
    assert _tree_bytes(repo) == before
    return reply


def _frozen(reply: dict) -> str:
    return "".join(Path(s["diff_path"]).read_text(encoding="utf-8") for s in reply["slices"])


def _outcomes(reply: dict, path: str) -> list:
    return [h["outcome"] for h in reply["shared_hunks"] if h["path"] == path]


def _added(lines: list) -> list:
    return [f"+{ln}" for ln in lines if ln]


def test_a_blob_recorded_call_survives_a_peer_quoting_one_of_its_lines(repo: Path) -> None:
    own = _own_hook()
    own_check = [*HEAD_CHECK, *OWN_CHECK]
    _put(repo, HOOK, own)
    _put(repo, CHECK, own_check)
    _record(repo, {HOOK: own, CHECK: own_check})
    _stale_peer(repo)

    reply = _prep(repo)

    assert reply["error"] is None, reply
    frozen = _frozen(reply).splitlines()
    assert all(ln in frozen for ln in _added([*HELPER, *CALL])), frozen
    assert not {"narrowed", "dropped"} & set(_outcomes(reply, HOOK)), reply["shared_hunks"]
    assert all(ln in frozen for ln in _added(OWN_CHECK)), frozen
    assert {HOOK, CHECK} <= {f for s in reply["slices"] for f in s["files"]}
    assert not {"narrowed", "dropped"} & set(_outcomes(reply, CHECK)), reply["shared_hunks"]


def test_a_peer_edit_quoting_the_run_call_as_context_does_not_take_it(repo: Path) -> None:
    own = _own_hook()
    _put(repo, HOOK, own)
    _record(repo, {HOOK: own})
    quoted = _text(CALL)
    _peer_edits(repo, HOOK, quoted, quoted + "    peer_later()\n")

    reply = _prep(repo)

    assert reply["error"] is None, reply
    frozen = _frozen(reply).splitlines()
    assert all(ln in frozen for ln in _added([*HELPER, *CALL])), frozen


@pytest.mark.parametrize("live", [True, False], ids=["live", "halted"])
@pytest.mark.parametrize("blob_holds_peer", [False, True])
def test_a_peer_own_journaled_hunk_stays_out(
    repo: Path, monkeypatch: pytest.MonkeyPatch, live: bool, blob_holds_peer: bool
) -> None:
    monkeypatch.setattr(run_token, "is_live", lambda root, rid: live and rid == PEER)
    tree = _own_hook(peer_line=True)
    _put(repo, HOOK, tree)
    _record(repo, {HOOK: tree if blob_holds_peer else _own_hook()})
    _peer_edits(repo, HOOK, "TAIL_C = 3\n", PEER_LINE + "\n")

    reply = _prep(repo)

    assert reply["error"] is None, reply
    frozen = _frozen(reply).splitlines()
    assert f"+{PEER_LINE}" not in frozen
    assert all(ln in frozen for ln in _added([*HELPER, *CALL])), frozen


@pytest.mark.parametrize("live", [True, False], ids=["live", "halted"])
def test_a_peer_line_merged_into_the_run_own_block_is_cut_out(
    repo: Path, monkeypatch: pytest.MonkeyPatch, live: bool
) -> None:
    monkeypatch.setattr(run_token, "is_live", lambda root, rid: live and rid == PEER)
    tree = _own_hook(extra_call=(MERGED_PEER_LINE,))
    _put(repo, HOOK, tree)
    _record(repo, {HOOK: tree})
    _peer_edits(repo, HOOK, "        return 0\n", "        return 0\n" + MERGED_PEER_LINE + "\n")

    reply = _prep(repo)

    assert reply["error"] is None, reply
    frozen = _frozen(reply).splitlines()
    assert f"+{MERGED_PEER_LINE}" not in frozen
    assert all(ln in frozen for ln in _added([*HELPER, *CALL])), frozen


@pytest.mark.parametrize("live", [True, False], ids=["live", "halted"])
def test_a_peer_hunk_made_only_of_head_lines_stays_out(
    repo: Path, monkeypatch: pytest.MonkeyPatch, live: bool
) -> None:
    monkeypatch.setattr(run_token, "is_live", lambda root, rid: live and rid == PEER)
    tree = [*_own_hook(), "TAIL_A = 1"]
    _put(repo, HOOK, tree)
    _record(repo, {HOOK: tree})
    _peer_edits(repo, HOOK, "TAIL_D = 4\n", "TAIL_D = 4\nTAIL_A = 1\n")

    reply = _prep(repo)

    assert reply["error"] is None, reply
    frozen = _frozen(reply).splitlines()
    assert "+TAIL_A = 1" not in frozen, frozen
    assert all(ln in frozen for ln in _added([*HELPER, *CALL])), frozen


@pytest.mark.parametrize(
    "old, new, kept",
    [
        ("TAIL_B = 2\nGONE_EARLIER = 0\n", "GONE_EARLIER = 0\n", True),
        ("TAIL_B = 2\n", "", False),
    ],
    ids=["landed-peer-edit", "pending-peer-deletion"],
)
def test_a_run_deletion_is_taken_only_by_a_peer_deletion_that_applies_to_head(
    repo: Path, old: str, new: str, kept: bool
) -> None:
    tree = [ln for ln in _own_hook() if ln != "TAIL_B = 2"]
    _put(repo, HOOK, tree)
    _record(repo, {HOOK: tree})
    _peer_edits(repo, HOOK, old, new)

    reply = _prep(repo)

    assert reply["error"] is None, reply
    frozen = _frozen(reply).splitlines()
    assert ("-TAIL_B = 2" in frozen) is kept, frozen
    assert all(ln in frozen for ln in _added([*HELPER, *CALL])), frozen


def test_an_unrecorded_call_survives_a_peer_quoting_one_of_its_lines(repo: Path) -> None:
    _put(repo, HOOK, _own_hook())
    _put(repo, CHECK, [*HEAD_CHECK, *OWN_CHECK])
    _declare(repo, HOOK, CHECK)
    _stale_peer(repo)

    reply = _prep(repo)

    assert reply["error"] is None, reply
    frozen = _frozen(reply).splitlines()
    assert all(ln in frozen for ln in _added([*HELPER, *CALL, *OWN_CHECK])), frozen
    assert {HOOK, CHECK} <= {f for s in reply["slices"] for f in s["files"]}
    for path in (HOOK, CHECK):
        assert not {"narrowed", "dropped"} & set(_outcomes(reply, path)), reply["shared_hunks"]


@pytest.mark.parametrize(
    "new",
    [
        "        return 0\n" + MERGED_PEER_LINE + "\n",
        "        return 0\n" + MERGED_PEER_LINE + "\n    record_peer_total(prompt)\n    record_peer_end(prompt)\n",
    ],
    ids=["whole-edit-merged", "two-lines-of-a-longer-edit-merged"],
)
def test_a_peer_edit_merged_into_an_unrecorded_block_is_still_left_out(repo: Path, new: str) -> None:
    merged = [MERGED_PEER_LINE] if new.count("\n") == 2 else [MERGED_PEER_LINE, "    record_peer_total(prompt)"]
    _put(repo, HOOK, _own_hook(extra_call=tuple(merged)))
    _declare(repo, HOOK)
    _peer_edits(repo, HOOK, "        return 0\n", new)

    reply = _prep(repo)

    assert reply["error"] is None, reply
    frozen = _frozen(reply).splitlines()
    assert not any(f"+{ln}" in frozen for ln in merged), frozen


def test_the_invoke_cli_reply_holds_the_helper_and_the_call(tmp_path: Path) -> None:
    _init(tmp_path)
    own = _own_hook()
    _put(tmp_path, HOOK, own)
    _record(tmp_path, {HOOK: own})
    _stale_peer(tmp_path)
    engine = Path(__file__).resolve().parents[3]
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(engine), env.get("PYTHONPATH")]))
    before = _tree_bytes(tmp_path)

    proc = subprocess.run(
        [sys.executable, "-m", "coordinator_core.invoke", "--repo", str(tmp_path), "review.prep",
         json.dumps(_params(tmp_path))],
        capture_output=True, text=True, cwd=str(tmp_path), timeout=300, env=env, **no_console_creationflags(),
    )

    assert proc.returncode == 0, (proc.returncode, proc.stdout[-2000:], proc.stderr[-2000:])
    assert _tree_bytes(tmp_path) == before
    out = json.loads(proc.stdout[proc.stdout.index("{"):])
    frozen = _frozen(out.get("result", out)).splitlines()
    assert all(ln in frozen for ln in _added([*HELPER, *CALL])), frozen


def _print(repo: Path, run_id: str, sha: str, window_start: float) -> None:
    (record_dir(repo, run_id) / run_write_prints.PRINTS_FILE).write_text(json.dumps({HOOK: sha}), encoding="utf-8")
    run_write_prints.log_prints(repo, run_id, {HOOK: sha}, window_start=window_start)


def _peer_printed_the_whole_file_first(repo: Path, tree: list) -> None:
    """The peer journals only its own line; its print of the whole file, the run's hunks included, is older
    than the run's print of the same bytes."""
    _declare(repo, HOOK)
    _peer_edits(repo, HOOK, "TAIL_C = 3\n", PEER_LINE + "\n")
    sha = git_objects.write_object(resolve_git_common_dir(repo), b"blob", _text(tree).encode("utf-8"))
    _print(repo, PEER, sha, 0.0)
    _print(repo, RUN, sha, time.time() + 60)


@pytest.mark.parametrize("journaled", [True, False], ids=["run-journaled-the-call", "run-journaled-nothing"])
def test_a_peer_blob_over_the_whole_file_does_not_drop_a_file_the_run_journaled(
    repo: Path, journaled: bool
) -> None:
    tree = _own_hook(peer_line=True)
    _put(repo, HOOK, tree)
    _peer_printed_the_whole_file_first(repo, tree)
    if journaled:
        own_edit_journal.append(
            record_dir(repo, RUN), HOOK, own_edit_journal.KIND_EDIT,
            _text(["        return 0", "    emit(prompt)"]),
            _text(["        return 0", *CALL, "    emit(prompt)"]), run_id=RUN,
        )

    view = rp._own_hunk_views(repo, RUN, [HOOK])[HOOK]

    if not journaled:
        assert view.drop, view
        return
    assert not view.drop and view.view is not None, view
    lines = view.view.decode("utf-8").splitlines()
    assert all(ln in lines for ln in [*HELPER, *CALL]), lines
    assert PEER_LINE not in lines, lines


# ---- shell edits ------------------------------------------------------------------------------

AGENT = "agent-exec"
SHELL_PY = "cd pkg\npython3 - <<'EOF'\nf = 'hook.py'\nopen(f, 'w').write('x')\nEOF\n"


def _transcript(repo: Path, monkeypatch: pytest.MonkeyPatch, *commands: str) -> None:
    """The run's one bound agent ran ``commands`` from the repo root; no journal entry."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(repo / ".git" / "claude"))
    rdir = record_dir(repo, RUN)
    (rdir / "run-stage.json").write_text(json.dumps({"session_id": SESSION}), encoding="utf-8")
    assert run_write_prints.bind_leg(repo, RUN, AGENT)
    folder = run_write_prints._session_workflows_dir(repo, SESSION) / "wf_1"
    folder.mkdir(parents=True, exist_ok=True)
    rows = [{"message": {"content": f"run {RUN}"}}]
    rows += [
        {"cwd": str(repo), "message": {"content": [
            {"type": "tool_use", "id": str(i), "name": "Bash", "input": {"command": c}}
        ]}}
        for i, c in enumerate(commands)
    ]
    (folder / f"agent-{AGENT}.jsonl").write_text(
        "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows), encoding="utf-8"
    )


@pytest.mark.parametrize(
    "command",
    [
        SHELL_PY,
        "sed -i '' 's/a/b/' pkg/hook.py",
        "cd pkg && cat >> hook.py <<'EOF'\nx = 1\nEOF",
        "cd pkg/tests; echo x > ../hook.py",
    ],
)
def test_a_shell_write_names_the_file(repo: Path, monkeypatch: pytest.MonkeyPatch, command: str) -> None:
    _declare(repo, HOOK)
    _transcript(repo, monkeypatch, command)
    assert own_edit_recover.shell_writes(repo, RUN, [HOOK]) == {HOOK}


@pytest.mark.parametrize(
    "command",
    ["sed -n 1,5p pkg/hook.py", "git diff -- pkg/hook.py > out.txt", "grep -n x pkg/hook.py 2>/dev/null"],
)
def test_a_shell_read_does_not_name_the_file(repo: Path, monkeypatch: pytest.MonkeyPatch, command: str) -> None:
    _declare(repo, HOOK)
    _transcript(repo, monkeypatch, command)
    assert own_edit_recover.shell_writes(repo, RUN, [HOOK]) == set()


def _shell_edit_beside_a_dropped_file(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """HOOK is shell-edited and a halted peer's records claim the whole of CHECK's delta, also shell-edited."""
    _put(repo, HOOK, _own_hook())
    _put(repo, CHECK, [*HEAD_CHECK, *OWN_CHECK])
    _declare(repo, HOOK, CHECK)
    _transcript(repo, monkeypatch, "sed -i '' 's/a/b/' pkg/hook.py pkg/tests/test_hook.py")
    _peer_edits(repo, CHECK, "    return None\n", _text(["    return None", *OWN_CHECK]))


def test_a_shell_edited_file_left_out_of_the_slices_is_named_and_stored(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _shell_edit_beside_a_dropped_file(repo, monkeypatch)

    reply = _prep(repo)

    entries = {e["path"]: e for e in reply["unattributed_edits"]}
    assert CHECK in entries, reply
    assert not any(x["reason"] == "no-delta" and x["path"] in entries for x in reply["excluded"])
    assert not any("test_free_skill" in h["text"] for h in entries[CHECK]["hunks"])
    assert _prep(repo)["unattributed_edits"] == reply["unattributed_edits"]
    stored = rp.stored_reply_for_run(repo, SESSION, _params(repo)["base"], run_key=RUN)
    assert stored["unattributed_edits"] == reply["unattributed_edits"]


def test_every_declared_path_unattributed_errors_with_the_hunks(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(repo, HOOK, _own_hook())
    _declare(repo, HOOK)
    _transcript(repo, monkeypatch, SHELL_PY)
    # The view drops the file: nothing of it is attributed.
    monkeypatch.setattr(rp, "_peer_evidence", lambda *a, **kw: {HOOK: (PEER,)})
    monkeypatch.setattr(rp, "_own_hunk_views", lambda *a, **kw: {HOOK: rp._PathView(None, False, True, (("dropped", PEER),))})

    reply = rp._handler(_params(repo), repo)

    assert [e["path"] for e in reply["unattributed_edits"]] == [HOOK], reply
    assert reply["unattributed_edits"][0]["hunks"], reply
    assert HOOK in reply["error"] and "names_free_skill" in reply["error"]


def test_the_review_wave_prompt_asks_for_the_unattributed_files() -> None:
    assert "unattributed_edits" in _wave_prep_instruction("m", "b", "p", None, grouped=False, run_id="r")
    assert "unattributed_edits" not in _wave_prep_instruction("m", "b", "p", None, grouped=False, paths_literal="[]")
