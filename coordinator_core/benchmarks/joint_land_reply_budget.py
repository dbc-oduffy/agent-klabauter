"""Joint-land reply budget: what `dispatch.land_run {"joint": [a, b]}` costs in process time before it replies.

Builds a two-run co-tenant cycle in a scratch git repo, counts every detached spawn (none really starts), and
drives `land_run._handler({"joint": ids})` once. Reports the reply status, process ms (never wall clock), the spawn
count and the reply receipt path when one is named. The bar is `BAR_MS` process time at one spawn; a reply that does
not carry `joint-land-started` reports the base shape (the verify or the leg gate runs inside the dispatch).
`measure()` is the entry a pin test drives.

Run: `python coordinator_core/benchmarks/joint_land_reply_budget.py [--enforce-bar]`. Scratch lives in a throwaway
folder this script removes.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from coordinator_core.benchmarks import declare_benchmark_origin, fixture_settings_home
from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone, rmtree_or_raise
from coordinator_core.git.run import run_git

#: The reply bar (DR-344): process ms before the joint call replies.
BAR_MS = 500.0
A = "ask-20261121T100000-aaaaaa"
B = "ask-20261121T101000-bbbbbb"
SHARED = "bin/shared.py"
BASE = "".join(f"line{i}\n" for i in range(1, 9))


def _git(repo: Path, *args: str, stdin: bytes | None = None) -> str:
    done = run_git(list(args), cwd=str(repo), input=stdin, bulk=True)
    if done.returncode != 0:
        raise subprocess.CalledProcessError(done.returncode, ["git", *args], done.stdout, done.stderr)
    return done.stdout


def _blob(repo: Path, text: str) -> str:
    return _git(repo, "hash-object", "-w", "--stdin", stdin=text.encode("utf-8")).strip()


def _edit(text: str, line: int, to: str) -> str:
    rows = text.splitlines(keepends=True)
    rows[line - 1] = to + "\n"
    return "".join(rows)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _halt(root: Path, run_id: str, own: dict, own_shared: str) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run, halted_withheld_index
    from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE

    rd = root / "state/warp" / run_id
    rd.mkdir(parents=True, exist_ok=True)
    halted_run.write_halt_marker(rd, halted="co_tenant_wait", sizing_rel=None, run_base_sha=_git(root, "rev-parse", "HEAD").strip())
    withheld = [SHARED, *own]
    halted_run.record_withheld(rd, {p: "hunks" for p in withheld})
    kept = {SHARED: _blob(root, own_shared), **{p: _blob(root, t) for p, t in own.items()}}
    _write(rd / "kept.json", json.dumps({"chunks": {"X1": {"paths": kept}}, "plan_gate": None}))
    baseline = {p: _blob(root, _git(root, "show", f"HEAD:{p}")) for p in own}
    baseline[SHARED] = _blob(root, BASE)
    _write(rd / "manifest.json", json.dumps({"write_baseline": baseline}))
    deltas = {p: {"blob": _blob(root, t)} for p, t in own.items()}
    deltas[SHARED] = {"blob": _blob(root, own_shared)}
    _write(rd / WITHHELD_OWN_DELTA_FILE, json.dumps({"paths": deltas}))
    _write(rd / "withheld-prints.json", json.dumps({p: _blob(root, t) for p, t in own.items()}))
    halted_withheld_index.add_run(root, run_id, withheld)


def build_cycle(root: Path) -> list:
    """A scratch repo holding two halted runs that each withhold `SHARED`; returns their ids."""
    _git(root.parent, "init", "-q", str(root))
    _git(root, "config", "commit.gpgsign", "false")
    for rel, text in ((SHARED, BASE), ("a.py", "a0\n"), ("b.py", "b0\n"), ("bin/tests/test_shared.py", "def test_ok():\n    pass\n")):
        _write(root / rel, text)
    _git(root, "add", "--", SHARED, "a.py", "b.py", "bin/tests/test_shared.py")
    _git(root, "commit", "-q", "-m", "base")
    a_text, b_text = _edit(BASE, 1, "A-ONE"), _edit(BASE, 8, "B-EIGHT")
    _halt(root, A, {"a.py": "a1\n"}, a_text)
    _halt(root, B, {"b.py": "b1\n"}, b_text)
    _write(root / SHARED, _edit(a_text, 8, "B-EIGHT"))
    _write(root / "a.py", "a1\n")
    _write(root / "b.py", "b1\n")
    return [A, B]


def measure() -> dict:
    """Drive one joint call on a fresh two-run cycle: ``{status, process_ms, spawns, receipt, reply_keys}``."""
    from coordinator_core.ops.ceremony import detached_spawn
    from coordinator_core.ops.dispatch_emit import land_run

    declare_benchmark_origin()
    scratch = mkdtemp_for_clone(Path(__file__).resolve().parents[2], prefix="joint-land-reply-").resolve()
    spawns: list = []
    real_spawn = detached_spawn.spawn_detached
    for key in ("AUTHOR", "COMMITTER"):
        os.environ.setdefault(f"GIT_{key}_NAME", "bench")
        os.environ.setdefault(f"GIT_{key}_EMAIL", "bench@example.invalid")
    try:
        with fixture_settings_home(scratch):
            root = scratch / "repo"
            ids = build_cycle(root)
            detached_spawn.spawn_detached = lambda *a, **k: spawns.append(a) or True
            start = time.process_time()
            reply = land_run._handler({"joint": ids}, root)
            elapsed_ms = (time.process_time() - start) * 1000.0
    finally:
        detached_spawn.spawn_detached = real_spawn
        rmtree_or_raise(scratch, label="joint-land-reply")
    return {
        "status": reply.get("status") or reply.get("awaiting") or reply.get("refused") or ("committed" if reply.get("committed") else "other"),
        "process_ms": round(elapsed_ms, 1),
        "spawns": len(spawns),
        "receipt": reply.get("receipt"),
        "reply_keys": sorted(reply),
    }


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(prog="joint_land_reply_budget")
    parser.add_argument("--enforce-bar", action="store_true", help=f"exit 1 unless the reply is joint-land-started under {BAR_MS:.0f}ms at 1 spawn")
    args = parser.parse_args(argv)
    result = measure()
    print(json.dumps(result, sort_keys=True))
    within = result["status"] == "joint-land-started" and result["process_ms"] < BAR_MS and result["spawns"] == 1
    print(f"bar: joint-land-started under {BAR_MS:.0f}ms process time at 1 spawn -> {'MET' if within else 'NOT MET'}")
    return 1 if args.enforce_bar and not within else 0


if __name__ == "__main__":
    raise SystemExit(main())
