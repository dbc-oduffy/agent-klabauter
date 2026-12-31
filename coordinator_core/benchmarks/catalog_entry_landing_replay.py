"""Replay of two landing outcomes through the real ops, in throwaway repos.

    python coordinator_core/benchmarks/catalog_entry_landing_replay.py [--in-process]

Ops driven: workflow.revise, review.prep, ceremony.commit_v2 (checkpoint), dispatch.land_run.
By default they go through the installed `coordinator-invoke`, which answers from the installed
engine, not this checkout; `--in-process` calls the checkout's handlers instead.

Prints one JSON object `{ok, withheld_absent, own_entries_only, commits, cases}` and exits 1 when
any of the first three is false. A refusing or failing op is reported in its case, never raised.

Trap: in invoke mode the run tokens live in the real settings home (the door finds its engine
there), so they are discarded before exit.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest import mock

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from coordinator_core import _settings_home
from coordinator_core.benchmarks import declare_benchmark_origin, fixture_settings_home
from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone, rmtree_or_raise
from coordinator_core.contract.emit_op_catalog import render_contracts
from coordinator_core.contract.landing_render import GENERATED
from coordinator_core.git.run import run_git
from coordinator_core.win_portability import no_console_creationflags

SELF = "5e1f0000-0000-4000-8000-0000000000c5"
PLAN = "docs/plans/p.md"
REGISTRY_MAP = "coordinator_core/ops/_registry_map.py"
FORBIDDEN = ("no own delta frozen", "too coarse")
_TIMEOUT_SECS = 300
_KEYS = ("op-catalog.json", "mcp-tools.json", "op-catalog.md")

PRED, RESUMED = "ask-20261222T090000-aaaaaa", "ask-20261222T100000-bbbbbb"
FIRST, SECOND = "ask-20261222T110000-cccccc", "ask-20261222T110001-dddddd"


def _git(repo: Path, args: list, data: bytes | None = None) -> bytes:
    done = run_git(args, cwd=str(repo), input=data, binary=True)
    if not done.ok:
        raise subprocess.CalledProcessError(done.returncode, ["git", *args], done.stdout_bytes, done.stderr)
    return done.stdout_bytes


def _write(repo: Path, rel: str, data: bytes) -> None:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_bytes(data)


def _module(op: str) -> str:
    return "coordinator_core/ops/" + op.replace(".", "_") + ".py"


def _catalogs(ops: dict) -> dict:
    """The three generated files for `{op name: description}`, keyed by repo-relative path."""
    contracts = [
        {
            "name": name, "description": doc, "summary": doc, "op_class": "mutating", "timeout_s": 30.0,
            "module": _module(name)[: -len(".py")].replace("/", "."),
            "params_schema": {"type": "object"},
        }
        for name, doc in sorted(ops.items())
    ]
    rendered = render_contracts(contracts)
    return {path: rendered[key].encode("utf-8") for path, key in zip(GENERATED, _KEYS)}


def _init_repo(parent: Path, name: str, files: dict) -> Path:
    repo = parent / name
    repo.mkdir()
    for args in (
        ["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "t"],
        ["config", "core.autocrlf", "false"],
    ):
        _git(repo, args)
    for rel, data in {PLAN: b"---\ntitle: p\n---\nbody\n", **files}.items():
        _write(repo, rel, data)
    _git(repo, ["add", "."])
    _git(repo, ["commit", "-q", "-m", "seed"])
    return repo


def _head_bytes(repo: Path, rel: str) -> bytes | None:
    try:
        return _git(repo, ["cat-file", "blob", f"HEAD:{rel}"])
    except subprocess.CalledProcessError:
        return None


def _committed(repo: Path, reply: dict) -> set:
    sha = reply.get("sha")
    return set(_git(repo, ["show", "--name-only", "--format=", sha]).decode().split()) if sha else set()


def _dirty(repo: Path) -> set:
    return {ln[3:] for ln in _git(repo, ["status", "--porcelain", "-uall"]).decode().splitlines()}


class Ops:
    """Calls one registered op against a fixture repo and keeps every reply."""

    def __init__(self, work: Path, in_process: bool) -> None:
        self.work = work
        self.in_process = in_process
        self.replies: list = []
        self.door = None
        if not in_process:
            home = _settings_home.settings_home()
            self.door = shutil.which("coordinator-invoke", path=str(Path(home) / "bin"))
            if self.door is None:
                raise RuntimeError(f"coordinator-invoke is not installed under {home}")

    def call(self, op: str, repo: Path, params: dict) -> dict:
        try:
            reply = self._in_process(op, repo, params) if self.in_process else self._invoke(op, repo, params)
        except Exception as exc:  # noqa: BLE001 -- an op that raises is a failed case, not a failed replay
            reply = {"error": f"{type(exc).__name__}: {exc}"}
        self.replies.append({"op": op, "reply": reply})
        return reply

    def _in_process(self, op: str, repo: Path, params: dict) -> dict:
        if op == "workflow.revise":
            from coordinator_core.ops.dispatch_emit import requirements_ledger

            return requirements_ledger._handler(params, repo_root=repo)
        if op == "review.prep":
            from coordinator_core.ops import review_prep

            return review_prep._handler(params, repo)
        if op == "ceremony.commit_v2":
            from coordinator_core.ops.ceremony import commit_v2

            return commit_v2._handler(params, repo_root=repo / ".git")
        from coordinator_core.ops.dispatch_emit import land_run

        # The close job is a detached child that would outlive the fixture repo.
        with mock.patch.object(land_run, "_launch_close_job", lambda *a, **k: True):
            return land_run._handler(params, repo_root=repo / ".git")

    def _invoke(self, op: str, repo: Path, params: dict) -> dict:
        params_file = self.work / "params.json"
        params_file.write_text(json.dumps(params), encoding="utf-8")
        proc = subprocess.run(
            [self.door, op, "--repo", str(repo), "--params-file", str(params_file), "--bare"],
            cwd=str(repo), capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=_TIMEOUT_SECS, **no_console_creationflags(),
        )
        try:
            return json.loads(proc.stdout)
        except ValueError:
            return {"error": f"rc={proc.returncode}: {proc.stdout[-2000:]} {proc.stderr[-2000:]}"}


class Run:
    """One run's records, script and live token in a fixture repo."""

    def __init__(
        self, repo: Path, run_id: str, paths: list, written: list, tokens: list, *, resumed_from: str | None = None
    ) -> None:
        from coordinator_core.ops.dispatch_emit import hand_edit_record, own_edit_journal, requirements_ledger, run_token
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
        from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker

        self.repo, self.run_id, self.paths = repo, run_id, paths
        requirements_ledger.start(repo, run_id, resumed_from=resumed_from, session_id=SELF)
        rdir = record_dir(repo, run_id)
        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / "manifest.json").write_text(
            json.dumps({"review_declared_paths": paths, "rows": [{"writes": paths}]}), encoding="utf-8"
        )
        listed = list(written)
        shas = _git(
            repo, ["hash-object", "-w", "--no-filters", "--stdin-paths"],
            "".join(f"{p}\n" for p in listed).encode(),
        ).decode().split()
        prints = dict(zip(listed, shas))
        (rdir / "write_prints.json").write_text(json.dumps(prints), encoding="utf-8")
        for rel in listed:
            own_edit_journal.append(rdir, rel, "write", "", (repo / rel).read_text(encoding="utf-8"))
        for rel in paths:
            if not (repo / rel).exists():
                hand_edit_record.record_deletion(rdir, rel)
        self.script = f"run-{run_id}.mjs"
        chunks = tuple(ChunkCommit(id=f"C{i}", title=f"t{i}", paths=(p,)) for i, p in enumerate(paths, 1))
        _write(repo, self.script, ("// emitted\n" + render_marker(CommitRequest(chunks=chunks)) + "\n").encode("utf-8"))
        _write(repo, f"{self.script}.emitted.json", json.dumps({"plan_relpath": PLAN}).encode("utf-8"))
        tokens.append((repo, run_id))
        run_token.mint(repo, run_id, self.script, session_id=SELF)

    def review(self, ops: Ops) -> dict:
        return ops.call("review.prep", self.repo, {
            "run_id": self.run_id, "base": _git(self.repo, ["rev-parse", "HEAD"]).decode().strip(),
            "worktree": True, "plan_path": PLAN, "session_id": SELF,
        })

    def checkpoint(self, ops: Ops, paths: list) -> dict:
        base = _git(self.repo, ["rev-parse", "HEAD"]).decode().strip()
        message = (
            f"checkpoint(wave 1): 1 rows — r1\n\nCheckpoint-Plan: {PLAN}\nCheckpoint-Base: {base}\n"
            f"Checkpoint-Run-Id: {self.run_id}\n"
        )
        return ops.call("ceremony.commit_v2", self.repo, {
            "paths": paths, "message": message, "session_id": SELF,
            "skip_missing": True, "gone_tracked_as_deleted": True,
        })

    def land(self, ops: Ops) -> dict:
        from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed

        return ops.call("dispatch.land_run", self.repo, {
            "script_path": self.script, "incomplete_chunks": [], "inline_review": reviewed(),
            "run_id": self.run_id, "session_id": SELF,
        })


def _review_paths(reply: dict) -> set:
    return {path for part in reply.get("slices") or [] for path in part.get("files") or []}


def _case_withheld(ops: Ops, parent: Path, tokens: list) -> dict:
    """A run resumed from one that withheld a path reviews, checkpoints and lands without it."""
    checkpointed, held, landed = "pkg/first.py", "pkg/held.py", "pkg/second.py"
    paths = [checkpointed, held, landed]
    # The checkpoint's path is new: a new file with a write print is supplied whole.
    repo = _init_repo(parent, "withheld", {p: b"x = 1\n" for p in (held, landed)})
    for p in paths:
        _write(repo, p, b"x = 2\n")
    Run(repo, PRED, [held], [], tokens)
    revised = ops.call("workflow.revise", repo, {
        "run_id": PRED, "withhold_paths": [{"path": held, "reason": "not this run's"}],
    })
    run = Run(repo, RESUMED, paths, paths, tokens, resumed_from=PRED)
    review = run.review(ops)
    checkpoint = run.checkpoint(ops, [checkpointed, held])
    landing = run.land(ops)

    in_checkpoint, in_landing = _committed(repo, checkpoint), _committed(repo, landing)
    reviewed_paths = _review_paths(review)
    # Compared by content: `git status` can miss a same-size edit after the engine rewrites the index.
    still_uncommitted = _head_bytes(repo, held) != (repo / held).read_bytes()
    absent = bool(reviewed_paths) and held not in reviewed_paths | in_checkpoint | in_landing and still_uncommitted
    ran = (
        revised.get("ok") is True and not review.get("error")
        and checkpointed in in_checkpoint and landed in in_landing
    )
    return {
        "withheld_absent": bool(absent and ran),
        "commits": [r["sha"] for r in (checkpoint, landing) if r.get("sha")],
    }


def _case_catalog_entries(ops: Ops, parent: Path, tokens: list) -> dict:
    """Two live runs change, add and remove different ops in one tree; each lands only its own."""
    seed = {"a.change": "old a", "a.removed": "gone a", "b.change": "old b", "b.removed": "gone b"}
    first_only = {"a.change": "new a", "a.added": "added a", "b.change": "old b", "b.removed": "gone b"}
    full = {"a.change": "new a", "a.added": "added a", "b.change": "new b", "b.added": "added b"}
    names = sorted({*seed, *full})
    registry = "OP_MODULE_MAP = {\n" + "".join(
        f'    "{n}": "{_module(n)[:-3].replace("/", ".")}",\n' for n in names
    ) + "}\n"
    repo = _init_repo(parent, "catalog", {
        REGISTRY_MAP: registry.encode("utf-8"), **{_module(n): b"V = 1\n" for n in seed}, **_catalogs(seed),
    })
    for prefix in ("a", "b"):
        _write(repo, _module(f"{prefix}.change"), b"V = 2\n")
        _write(repo, _module(f"{prefix}.added"), b"V = 1\n")
        (repo / _module(f"{prefix}.removed")).unlink()
    for rel, data in _catalogs(full).items():
        _write(repo, rel, data)

    def start(run_id: str, prefix: str) -> Run:
        changed, added, removed = (_module(f"{prefix}.{kind}") for kind in ("change", "added", "removed"))
        return Run(repo, run_id, [changed, added, removed, *GENERATED], [changed, added, *GENERATED], tokens)

    first, second = start(FIRST, "a"), start(SECOND, "b")

    def committed_as(ops_map: dict) -> bool:
        return all(_head_bytes(repo, p) == data for p, data in _catalogs(ops_map).items())

    first_review = first.review(ops)
    first_landing = first.land(ops)
    after_first = (
        committed_as(first_only)
        and all((repo / p).read_bytes() == data for p, data in _catalogs(full).items())
        and set(GENERATED) <= _dirty(repo)
    )
    second_review = second.review(ops)
    second_checkpoint = second.checkpoint(ops, [_module("b.added"), *GENERATED])
    after_checkpoint = committed_as(full)
    second_landing = second.land(ops)

    removed_gone = all(_head_bytes(repo, _module(f"{p}.removed")) is None for p in ("a", "b"))
    added_landed = all(_head_bytes(repo, _module(f"{p}.added")) is not None for p in ("a", "b"))
    ran = not first_review.get("error") and not second_review.get("error")
    return {
        "own_entries_only": bool(
            ran and after_first and after_checkpoint and committed_as(full) and removed_gone and added_landed
        ),
        "commits": [r["sha"] for r in (first_landing, second_checkpoint, second_landing) if r.get("sha")],
    }


def replay(work: Path, in_process: bool) -> dict:
    """Run both cases under `work`; the reply object `main` prints."""
    from coordinator_core.ops.dispatch_emit import run_token

    out: dict = {"ok": False, "withheld_absent": False, "own_entries_only": False, "commits": [], "cases": {}}
    tokens: list = []
    clean = True
    try:
        for flag, case in (("withheld_absent", _case_withheld), ("own_entries_only", _case_catalog_entries)):
            try:
                ops = Ops(work, in_process)
                result = case(ops, work, tokens)
            except Exception as exc:  # noqa: BLE001 -- a failed case reports false beside its error
                out["cases"][flag] = {"error": f"{type(exc).__name__}: {exc}", "replies": []}
                clean = False
                continue
            out[flag] = result[flag]
            out["commits"] += result["commits"]
            said = json.dumps(ops.replies, default=str)
            found = [s for s in FORBIDDEN if s in said]
            clean = clean and not found
            if found or not result[flag]:
                out["cases"][flag] = {"forbidden": found, "replies": ops.replies}
    finally:
        for repo, run_id in tokens:
            with contextlib.suppress(Exception):
                run_token.discard(repo, run_id)
    out["ok"] = clean and out["withheld_absent"] and out["own_entries_only"]
    return out


def main(argv: list | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    in_process = "--in-process" in args
    work = mkdtemp_for_clone(Path(__file__).resolve().parents[2], prefix="catalog-entry-replay-")
    # Outside invoke mode the settings home moves into `work`; the context restores the environment.
    scope = fixture_settings_home(work) if in_process else mock.patch.dict(os.environ, {})
    try:
        with scope:
            declare_benchmark_origin()
            os.environ["COORDINATOR_SESSION_ID"] = SELF
            os.environ.pop("CLAUDE_SESSION_ID", None)
            os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
            result = replay(work, in_process)
    finally:
        rmtree_or_raise(work, label="catalog-entry-replay")
    print(json.dumps(result, default=str))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
