"""An m_plus run whose plan rows are all delivered into the halted run's withheld own delta (every row still
`disposition: open`, none stamped coded), refired after a ledger halt, resumes at the ledger and reaches the
commit phase: the real gate (`_handler`, arm m_plus) credits the rows, the composed script (agent legs stubbed
under node) runs verify then commit with no plan or executor leg and no 'no folded stage manifest' halt, and
the commit leg's params carry the withheld paths. A row with an undelivered write, or a record with no
withheld own delta, stays a row resume."""

from __future__ import annotations

import base64
import json
import re
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit.ask_contract import (
    ALL_LANDED_HALT_KIND,
    RECORD_DIR_ROOT,
    RESUME_LEDGER_KIND_FIELD,
    halted_record_message,
)
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.ask_gate import _handler
from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE
from coordinator_core.ops.dispatch_emit.halt_tree_evict import EVICTED_FILE
from coordinator_core.ops.dispatch_emit.kept_work import blob_sha
from coordinator_core.ops.dispatch_emit.refire_inherited_scope import inherited_scope
from coordinator_core.ops.dispatch_emit.tests.conftest import write_run_scripts
from coordinator_core.ops.dispatch_emit.tests.test_all_landed_refire_e2e import (  # noqa: F401
    _MET,
    _RUN,
    _RULABLE,
    _run_composed,
)
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import ACCEPTED, REL, _put, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate_resume import PLAN_REL
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_HALTED_RUN = "warp-2026-10-01-gate-20261211T132540-05b99f"
_IDS = ("C1", "C2", "C3", "C4", "C5")
# C1 is the incident's shape: one write the run delivered, one it left unchanged (the worktree carries a
# peer's bytes there, so its current fingerprint is not the recorded blob).
_C1_HELD = "pkg/c1_held.py"
_C1_UNCHANGED = "pkg/c1_unchanged.py"
_HELD = {_C1_HELD, *(f"pkg/{i.lower()}.py" for i in _IDS[1:])}


def _git(root, *a):
    git_setup.run(["git", *a], cwd=str(root), check=True, capture_output=True, **no_console_creationflags())


def _write(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return blob_sha(path.read_bytes())


def _incident_shape(root, *, withheld_delta=True, undelivered_row=None, unreturned_row=None):
    """Plan rows C1-C5 all `open`; their writes held in the halted run's `withheld-own-delta.json`; C1's second
    write recorded in `evicted.json` with `blob == head`; an earlier ledger-check halt commit; no ledger pointer.
    `undelivered_row` names a row whose first write the run never held; every row but `unreturned_row` returned DONE."""
    _put(
        root, tshirt="L", route="plan", accepted=ACCEPTED, plan=PLAN_REL,
        requirement_register={
            "sources": [{"doc": REL, "ref": "ask"}],
            "rows": [
                {"id": i, "status": "open", "source_text": "t", "anchor": "relayed", "surface": "internal", "claimed_by": []}
                for i in _RULABLE
            ],
        },
    )
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@t.example")
    _git(root, "config", "user.name", "t")
    head_blob = _write(root, _C1_UNCHANGED, "base\n")
    _git(root, "add", _C1_UNCHANGED)
    _git(root, "commit", "-q", "-m", "base")
    _write(root, _C1_UNCHANGED, "base\nplus a peer's hunk\n")

    writes = {i: ([_C1_HELD, _C1_UNCHANGED] if i == "C1" else [f"pkg/{i.lower()}.py"]) for i in _IDS}
    deltas = {}
    for rel in sorted(_HELD):
        blob = _write(root, rel, f"# the run's own bytes for {rel}\n")
        if rel != writes.get(undelivered_row, [None])[0]:
            deltas[rel] = {"blob": blob}
    body = "".join(
        f"- id: {i}\n  title: T{i}\n  disposition: open\n  writes:\n" + "".join(f"    - {w}\n" for w in writes[i])
        for i in _IDS
    )
    (root / PLAN_REL).parent.mkdir(parents=True, exist_ok=True)
    (root / PLAN_REL).write_text(
        f"---\nrun_id: fixture\n---\n\n## Tasks\n\n```yaml plan-tasks\n{body}```\n", encoding="utf-8", newline="\n"
    )
    _git(root, "add", REL)
    _git(root, "commit", "-q", "-m", "sizing")

    record = root / RECORD_DIR_ROOT / _HALTED_RUN
    record.mkdir(parents=True)
    halted = {"status": "halted", "halted": "refusal", "reason": "no folded stage manifest", "sizing_rel": REL}
    halted["run_artifacts"] = {"withheld": {rel: "held for the terminal commit" for rel in deltas}}
    (record / "halted.json").write_text(json.dumps(halted), encoding="utf-8")
    manifest = {"rows": [{"id": i} for i in _IDS], "owed": [], "gated": [], "rulable_ids": list(_RULABLE)}
    (record / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    from coordinator_core.ops.dispatch_emit import row_returns

    returns = {i: {"text": "DONE", "sha256": row_returns.digest("DONE")} for i in _IDS if i != unreturned_row}
    (record / row_returns.RETURNS_FILE).write_text(json.dumps(returns), encoding="utf-8")
    evicted = {_C1_UNCHANGED: {"blob": head_blob, "head": head_blob}}
    (record / EVICTED_FILE).write_text(json.dumps(evicted), encoding="utf-8")
    if withheld_delta:
        (record / WITHHELD_OWN_DELTA_FILE).write_text(json.dumps({"paths": deltas}), encoding="utf-8")
    _git(root, "add", "state")
    message = halted_record_message(_HALTED_RUN, {"halted": "ledger-check", "plan": PLAN_REL})
    _git(root, "commit", "-q", "-m", message)
    write_run_scripts(root, _RUN)


def _gate(root):
    return _handler({"sizing_path": REL, "run_id": _RUN}, repo_root=root)


def test_the_gate_credits_every_withheld_row_and_resumes_at_the_ledger_at_arm_m_plus(repo):  # noqa: F811
    _incident_shape(repo)
    out = _gate(repo)
    assert out["arm"] == "m_plus" and out["halt"] is None, out["halt"]
    assert out.get("resume_rows") is None, out.get("resume_rows")
    assert out["resume_ledger"][RESUME_LEDGER_KIND_FIELD] == ALL_LANDED_HALT_KIND
    assert out["resume_ledger"]["unlanded"] == []


def test_an_all_done_refire_reaches_commit_with_the_withheld_paths_and_no_fold_halt(repo, m_plus_known_arm):  # noqa: F811
    if shutil.which("node") is None:
        pytest.skip("node not on PATH")
    _incident_shape(repo)
    out = _run_composed(repo, _MET)
    labels = [c["label"] for c in out["calls"]]
    res = out["result"]
    assert res["halted_by"] is None, res["halted_by"]
    assert "no folded stage manifest" not in json.dumps(res)
    assert labels.index("verify") < labels.index("commit")
    assert not {"plan", "prior-art", "exec", "ledger-remaining", "ledger-replan"} & set(labels), labels
    assert res["commit"]["committed"] is True
    commit_prompt = next(c["prompt"] for c in out["calls"] if c["label"] == "commit")
    params = json.loads(base64.b64decode(re.search(r"TERMINAL-COMMIT-PARAMS-B64: (\S+)", commit_prompt).group(1) + "=="))
    assert params["resume_ledger"]["blocking"] == list(_RULABLE) and params["script_path"] == "scratch/warp/x.mjs"
    # The commit derives its paths from the ledger resume's predecessor: every held path is inherited scope.
    inherited = inherited_scope(repo, _gate(repo)["resume_ledger"], _RUN)
    assert _HELD <= set(inherited), sorted(inherited)


def test_a_row_with_a_write_the_run_never_held_stays_a_row_resume(repo):  # noqa: F811
    _incident_shape(repo, undelivered_row="C3")
    out = _gate(repo)
    assert out["arm"] == "m_plus"
    # C1 (a held write plus an unchanged one) and C2, C4, C5 are credited; only C3 is re-staged.
    assert out.get("resume_rows") == ["C3"] and out.get("resume_ledger") is None, out


def test_without_a_withheld_own_delta_the_unchanged_write_row_stays_open(repo):  # noqa: F811
    _incident_shape(repo, withheld_delta=False)
    from coordinator_core.ops.dispatch_emit.sizing_fire import withheld_delivered_rows

    plan_rows = [
        {"id": "C1", "disposition": "open", "writes": [_C1_UNCHANGED]},
        {"id": "C2", "disposition": "open", "writes": [_C1_HELD]},
    ]
    assert withheld_delivered_rows(repo, plan_rows, _HALTED_RUN) == frozenset()
    out = _gate(repo)
    assert out.get("resume_rows") == list(_IDS) and out.get("resume_ledger") is None, out
