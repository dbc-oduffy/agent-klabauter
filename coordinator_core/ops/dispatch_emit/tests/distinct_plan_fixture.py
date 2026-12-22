"""A halted run plus a sha-pinned replacement draft outside its repo, for the distinct-plan ops.

``python3 -m coordinator_core.ops.dispatch_emit.tests.distinct_plan_fixture <empty dir>`` builds it and prints
``repo``, ``run_id``, ``draft_path`` and ``plan_sha256`` as JSON. Every value is invented. Spawns nothing.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import yaml

from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

ANCESTOR = "warp-distinct-fixture-20260101T000000-aaaaaa"
RUN = "warp-distinct-fixture-20260102T000000-bbbbbb"
NEXT = "warp-distinct-fixture-20260103T000000-cccccc"
LAST = "warp-distinct-fixture-20260104T000000-dddddd"
CHAIN = (ANCESTOR, RUN, NEXT, LAST)

SIZING = "state/sizings/2026-01/2026-01-01-distinct-fixture-aaaaaa.yaml"
PLAN_NAME = "distinct-fixture-plan.md"
OLD_PLAN = f"docs/plans/2026-01/{PLAN_NAME}"
SCOPE_APPROVAL_ID = "0a1b2c3d4e5f"
EVIDENCE_FILE = "evidence-9f8e7d6c5b4a.json"
WRITES = ("pkg/alpha.py", "pkg/beta.py", "tests/test_alpha.py")
EVIDENCE_IDS = tuple(f"tests/test_prove.py::test_case_{n:02d}" for n in range(1, 18))
REGISTER = tuple(f"R{n}" for n in range(1, 6))
STOP_SENTENCE = "Stop after the plan."


def _write(path: Path, data: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode("utf-8"))


def _draft() -> str:
    claims = ", ".join(REGISTER)
    owed = "".join(f"      - {i}\n" for i in EVIDENCE_IDS)
    return (
        f"---\ntitle: distinct fixture\ncreated: 2026-01-02\nstatus: draft\nsizing_object: {SIZING}\n"
        f"register_claims:\n  sizing: {SIZING}\n  rows: [{claims}]\n---\n# Distinct fixture\n\n"
        "## Tasks\n\n```yaml plan-tasks\n"
        "- id: C1\n  title: retired one\n  change_kind: code-edit\n  surface: pkg/one.py\n"
        "  writes: [pkg/one.py]\n  disposition: voided\n"
        "- id: C2\n  title: retired two\n  change_kind: code-edit\n  surface: pkg/two.py\n"
        "  writes: [pkg/two.py]\n  disposition: voided\n"
        f"- id: C4\n  title: build\n  change_kind: code-edit\n  surface: {WRITES[0]}\n"
        f"  writes: [{', '.join(WRITES)}]\n  register_rows: [{claims}]\n  disposition: open\n  body: build it\n"
        "- id: C3\n  title: prove\n  change_kind: code-edit\n  surface: tests/test_prove.py\n"
        f"  writes: [tests/test_prove.py]\n  register_rows: [{claims}]\n  disposition: open\n"
        "  depends_on:\n  - chunk: C4\n    gate_kind: output-consumption-runtime\n    note: proves the build\n"
        f"  body: |\n    evidence_ids:\n{owed}```\n"
    )


def _sizing() -> str:
    doc = {
        "schema": "sizing-object", "intent": "continue a halted run on a distinct plan",
        "estimate": {"tshirt": "M", "provisional": True}, "route": "plan", "detents": [], "fork": None,
        "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "plan": OLD_PLAN,
        "requirement_register": {
            "sources": [{"doc": SIZING, "ref": "relayed ask"}],
            "rows": [
                {"id": r, "source_text": f"requirement {r} of the fixture", "anchor": "relayed",
                 "surface": "internal", "status": "open", "claimed_by": []}
                for r in REGISTER
            ],
        },
    }
    return yaml.safe_dump(doc, sort_keys=False)


def build(dest: Path) -> dict:
    """Build the fixture under the empty directory `dest`; returns `{repo, run_id, draft_path, plan_sha256}`."""
    dest = Path(dest).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    if any(dest.iterdir()):
        raise ValueError(f"{dest} is not empty")
    root = dest / "repo"
    _write(root / ".git" / "HEAD", "ref: refs/heads/main\n")
    _write(root / ".git" / "config", "[core]\n\trepositoryformatversion = 0\n\tbare = false\n")
    (root / ".git" / "objects").mkdir()
    (root / ".git" / "refs" / "heads").mkdir(parents=True)
    _write(root / OLD_PLAN, "---\ntitle: old plan\ncreated: 2026-01-01\nstatus: approved\n---\n# Old\n")
    _write(root / SIZING, _sizing())

    for run_id in CHAIN:
        rl.start(root, run_id)
        rl.bind(root, run_id, SIZING)
    for earlier, later in zip(CHAIN, CHAIN[1:]):
        base = record_dir(root, earlier)
        rl._write_run(base, {**rl.read_run(base), rl.SUCCESSORS_FIELD: [later]})
        base = record_dir(root, later)
        rl._write_run(base, {**rl.read_run(base), rl.RESUMED_FROM_FIELD: earlier})

    holders = (ANCESTOR, RUN, RUN, NEXT, LAST)
    notes: dict[str, list[dict]] = {run_id: [] for run_id in CHAIN}
    for n, (holder, row) in enumerate(zip(holders, REGISTER), start=1):
        notes[holder].append({"note": f"Hold {row} as written.", "at": f"2026-01-0{n}T00:00:00Z"})
    notes[RUN].append({"note": STOP_SENTENCE, "at": "2026-01-06T00:00:00Z"})
    for run_id, lines in notes.items():
        _write(record_dir(root, run_id) / rl.NOTES_FILE, "".join(json.dumps(x) + "\n" for x in lines))

    for run_id in CHAIN:
        record = record_dir(root, run_id)
        _write(record / "halted.json", json.dumps(
            {"status": "halted", "halted": "parked", "sizing_rel": SIZING, "plan": OLD_PLAN}))
        _write(record / "resume.json", json.dumps({"resume_plan_rel": OLD_PLAN}))
    record = record_dir(root, RUN)
    _write(record / "manifest.json", json.dumps({"plan_path": OLD_PLAN, "rows": [{"id": "C1"}, {"id": "C2"}]}))
    _write(record / EVIDENCE_FILE, json.dumps({"id": "9f8e7d6c5b4a", "result": "halted"}))
    _write(root / "scratch" / "warp" / f"{RUN}.workflow.mjs",
           "export const meta = { name: 'x' }\nreturn 1;\n")

    draft = dest / "outside" / PLAN_NAME
    _write(draft, _draft())
    return {
        "repo": str(root), "run_id": RUN, "draft_path": str(draft),
        "plan_sha256": hashlib.sha256(draft.read_bytes()).hexdigest(),
    }


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        sys.stderr.write("usage: distinct_plan_fixture <empty dir>\n")
        return 2
    print(json.dumps(build(Path(argv[0])), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
