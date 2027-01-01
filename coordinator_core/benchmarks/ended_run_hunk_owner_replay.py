"""Replay a landing run whose own file was handed to a long-ended peer run, through `dispatch.measured_rev`.

Builds a scratch repo (an 829-line file edited near lines 326 and 770, a landing run's records and a peer record
weeks older) per case and calls the installed `coordinator-invoke`, which serves the published engine unless
`--engine-from-tree` is passed. Prints the engine sha, then one JSON line per case; with `--engine-from-tree` each
case runs on both the warm and the cold route. Exit 0 only when an engine sha was read, `own-whole` and
`own-journal` carry no `peer_hunks` entry, `genuine-halted` names the halted holder and its
`dispatch.release_halted_path` call, and `late-peer` and `second-owner` name the live peer and leave its line out
of the landing run's blob. `--scan-cost` runs no case: it times the whole-tree record scan of the repository it is
run from."""

from __future__ import annotations

import argparse
import contextlib
import inspect
import json
import shutil
import statistics
import subprocess
import sys
import time
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from coordinator_core.benchmarks import declare_benchmark_origin, fixture_settings_home
from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone, rmtree_or_raise
from coordinator_core.git.run import run_git
from coordinator_core.win_portability import no_console_creationflags

PATH = "pkg/big.py"
LINES = 829
OWN_LINES = (326, 770)
PEER_LINE = 100
PEER_AGE_SECS = 30 * 86400
#: A halted run older than `halted_hold_release.STALE_HOLD_BOUND_SECONDS` holds nothing, so a genuine holder is recent.
HOLDER_AGE_SECS = 600
CASES = ("own-whole", "own-journal", "genuine-halted", "late-peer", "second-owner")
#: `{case: (the landing run's edited lines, the live peer's edited line)}`. `late-peer` edits lie close enough for
#: attribution to be readable; `second-owner` edits are past `run_hunk_claims.MAX_MATCHED_MIDDLE`.
LIVE_PEER_CASES = {"late-peer": ((OWN_LINES[0],), 300), "second-owner": (OWN_LINES, PEER_LINE)}
#: Older than the second owner, so it sorts first in hold order.
FIRST_OWNER_AGE_SECS = 1200
FIRST_OWNER_LINE = 600
SCAN_REPEATS = 9
RELEASE_OP = "dispatch.release_halted_path"
TIMEOUT_SECS = 120


class ReplayError(RuntimeError):
    """The replay could not run; never a pass."""


def _git(root: Path, *args: str, data: Optional[bytes] = None) -> str:
    done = run_git(args, cwd=str(root), input=data, binary=True)
    if not done.ok:
        raise subprocess.CalledProcessError(done.returncode, ["git", *args], done.stdout_bytes, done.stderr)
    return done.stdout_bytes.decode("utf-8").strip()


def _blob(root: Path, text: str) -> str:
    return _git(root, "hash-object", "-w", "--stdin", "--no-filters", data=text.encode("utf-8"))


def _line(number: int, mark: str = "") -> str:
    return f"x_{number} = '{mark}'\n" if mark else f"x_{number} = {number}\n"


def _body(*, peer: bool = False, own: bool = False) -> str:
    rows = [_line(i) for i in range(1, LINES + 1)]
    if peer:
        rows[PEER_LINE - 1] = _line(PEER_LINE, "PEER-EDIT")
    if own:
        for number in OWN_LINES:
            rows[number - 1] = _line(number, "OWN-EDIT")
    return "".join(rows)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _write_json(path: Path, data: Any) -> None:
    _write(path, json.dumps(data))


def _run_id(age_secs: int, suffix: str) -> str:
    return f"ask-{time.strftime('%Y%m%dT%H%M%S', time.gmtime(time.time() - age_secs))}-{suffix}"


def _record(root: Path, run_id: str, baseline: str, **extra: Any) -> Path:
    record = root / "state" / "warp" / run_id
    _write_json(record / "manifest.json", {
        "run_dir": f"scratch/warp/{run_id}",
        "rows": [{"id": "C1", "agent_type": "coordinator:executor", "writes": [PATH], "wave": 0}],
        "review_declared_paths": [PATH],
        "write_baseline": {PATH: baseline},
        **extra,
    })
    _write_json(record / "run.json", {"run_id": run_id})
    return record


def _seed_repo(root: Path) -> tuple[str, str]:
    """A repo at `root` with `PATH` committed; `(commit sha, blob sha)`."""
    _git(root, "init", "-q")
    for key, value in (("user.email", "replay@example.com"), ("user.name", "replay"), ("core.autocrlf", "false")):
        _git(root, "config", key, value)
    _write(root / PATH, _body())
    _git(root, "add", "--", PATH)
    _git(root, "commit", "-q", "-m", "seed")
    return _git(root, "rev-parse", "HEAD"), _git(root, "rev-parse", f"HEAD:{PATH}")


def _marked(marks: dict[int, str]) -> str:
    return "".join(_line(i, marks.get(i, "")) for i in range(1, LINES + 1))


def _journal(record: Path, numbers: tuple[int, ...], mark: str) -> None:
    _write(record / "own-edits.jsonl", "".join(
        json.dumps({
            "path": PATH, "kind": "edit", "old": _line(n), "new": _line(n, mark), "replace_all": False,
        }) + "\n"
        for n in numbers
    ))


def _stage_dirt(record: Path, pre_stage: dict) -> None:
    _write_json(record / "stage-dirt.json", {
        "schema": 3,
        "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "marker_ns": time.time_ns(),
        "pre_stage": pre_stage,
    })


def _go_live(root: Path, run_id: str) -> None:
    """Make `run_id` an unlanded live run by the records a real one leaves: a session record with fresh
    activity, a run token bound to it and a live-run index entry naming `PATH`."""
    from coordinator_core.ops.dispatch_emit import live_run_index, run_token
    from coordinator_core.session import core

    sid = f"replay-{run_id}"
    _write_json(Path(core.session_dir(sid, str(root))) / "meta.json", {
        "session_id": sid, "last_activity": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    })
    run_token.mint(root, run_id, "replay.mjs", marker=True, session_id=sid)
    live_run_index.stage(root, run_id, [PATH], time.time())


def _build_live_peer_case(root: Path, case: str) -> tuple[str, str]:
    """The landing run stages a clean file, edits it and prints it; a live peer then edits it, journaled.
    `second-owner` adds an older halted run that withholds the path and whose journaled hunk is gone."""
    own_lines, peer_line = LIVE_PEER_CASES[case]
    seed, seed_blob = _seed_repo(root)
    own_run, peer_run = _run_id(0, "cccccc"), _run_id(HOLDER_AGE_SECS, "bbbbbb")
    own = _record(root, own_run, seed_blob)
    _stage_dirt(own, {})
    own_marks = {n: "OWN-EDIT" for n in own_lines}
    _journal(own, own_lines, "OWN-EDIT")
    _write_json(own / "write_prints.json", {PATH: _blob(root, _marked(own_marks))})

    if case == "second-owner":
        first_run = _run_id(FIRST_OWNER_AGE_SECS, "aaaaaa")
        first = _record(root, first_run, seed_blob)
        _journal(first, (FIRST_OWNER_LINE,), "FIRST-EDIT")
        _write_json(first / "halted.json", {
            "status": "halted", "run_id": first_run, "run_base_sha": seed,
            "run_artifacts": {"withheld": {PATH: "halt-record-only"}},
        })

    peer = _record(root, peer_run, seed_blob)
    _journal(peer, (peer_line,), "PEER-EDIT")
    _go_live(root, peer_run)
    _write(root / PATH, _marked({**own_marks, peer_line: "PEER-EDIT"}))
    return own_run, peer_run


def build_case(root: Path, case: str) -> tuple[str, str]:
    """The scratch repo of `case` at `root`; `(landing run id, peer run id)`."""
    if case in LIVE_PEER_CASES:
        return _build_live_peer_case(root, case)
    halted = case == "genuine-halted"
    seed, seed_blob = _seed_repo(root)

    own_run, peer_run = _run_id(0, "bbbbbb"), _run_id(HOLDER_AGE_SECS if halted else PEER_AGE_SECS, "aaaaaa")
    peer_blob = _blob(root, _body(peer=True))
    peer = _record(root, peer_run, seed_blob)
    _write_json(peer / "halted.json", {
        "status": "halted" if halted else "resumed",
        "run_base_sha": seed,
        "run_artifacts": {"withheld": {PATH: "halt-record-only"}},
    })
    _write_json(peer / "kept.json", {"chunks": {"C1": {"paths": {PATH: peer_blob}}}, "plan_gate": None})

    pre_stage = {PATH: peer_blob} if halted else {}
    own = _record(
        root, own_run, peer_blob if halted else seed_blob,
        **({"foreign_at_baseline": pre_stage} if halted else {}),
    )
    if halted:
        _write(own / "stage-dirt-blobs" / peer_blob, _body(peer=True))
    _stage_dirt(own, pre_stage)
    tree = _body(peer=halted, own=True)
    _write(root / PATH, tree)
    _journal(own, OWN_LINES, "OWN-EDIT")
    if case != "own-journal":
        _write_json(own / "write_prints.json", {PATH: _blob(root, tree)})
    return own_run, peer_run


def _invoke(exe: str, root: Path, op: str, params: dict, env: Optional[dict] = None) -> dict:
    """The `result` of one installed-`coordinator-invoke` call; `ReplayError` on any other outcome."""
    try:
        done = subprocess.run(
            [exe, "--repo", str(root), op, json.dumps(params)],
            capture_output=True, timeout=TIMEOUT_SECS, env=env, **no_console_creationflags(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ReplayError(f"{op} did not run: {type(exc).__name__}: {exc}") from exc
    out = done.stdout.decode("utf-8", "replace")
    try:
        result = json.loads(out)["result"]
    except (ValueError, KeyError, TypeError) as exc:
        tail = (out + done.stderr.decode("utf-8", "replace"))[-800:]
        raise ReplayError(f"{op} answered no result (exit {done.returncode}): {tail}") from exc
    if done.returncode != 0 or not isinstance(result, dict):
        raise ReplayError(f"{op} failed (exit {done.returncode}): {out[-800:]}")
    return result


def _overlay_text(root: Path, reply: dict) -> str:
    """The overlay verdict detail naming the recorded peers; `ReplayError` when the tree cannot name a release call."""
    from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

    accepted = inspect.signature(cov.name_peer_owners).parameters
    keyword = next((name for name in ("root", "repo_root") if name in accepted), None)
    if keyword is None:
        raise ReplayError("name_peer_owners takes no repo root, so it cannot name the release call")
    outcome = cov.OverlayVerdict(verdict="red", detail="replayed test failure")
    return cov.name_peer_owners(outcome, reply, **{keyword: root}).detail


def _judge_live_peer(
    root: Path, reply: dict, entry: Optional[dict], peer_run: str, peer_line: int, line: dict,
) -> None:
    """Set `line["ok"]` when `entry` names `peer_run` for `peer_line` and the landing run's blob (the overlay
    tree's, else the measured one) holds its own edit and not the peer's."""
    overlay = reply.get("overlay_sha")
    blob = _git(root, "rev-parse", f"{overlay}:{PATH}") if overlay else reply["blobs"][PATH]
    text = _git(root, "cat-file", "blob", blob)
    line["peer_hunk_in_landing_blob"] = "PEER-EDIT" in text
    spans = str((entry or {}).get("lines", "")).split(", ")
    if not entry:
        line["error"] = "no peer is named: the peer's hunk is credited to the landing run"
    elif entry.get("owner") != peer_run:
        line["error"] = f"the live peer is not the named owner; named {entry.get('owner')}"
    elif not any(span.split(",")[0].split("-")[0] == str(peer_line) for span in spans):
        line["error"] = f"line {peer_line} is not among the peer's lines"
    elif "PEER-EDIT" in text or "OWN-EDIT" not in text:
        line["error"] = "the landing run's blob is not its own edit alone"
    else:
        line["ok"] = True


def scan_cost(root: Path, repeats: int = SCAN_REPEATS) -> dict:
    """Median, least and greatest seconds of `repeats` uncached `hunk_provenance._write_record_index(root)` reads
    (no `call_io_scope` is open, so nothing is memoised), with the run records read and record dirs listed.
    `halted_walk_median_s` is the separate `sibling_claims.halted_records` walk for one path."""
    from coordinator_core.git import call_io_scope
    from coordinator_core.ops.dispatch_emit import hunk_provenance, sibling_claims
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    if call_io_scope.scope_open():
        raise ReplayError("a call_io_scope is open, so the scan would be memoised")
    times, walks, records = [], [], 0
    for _ in range(repeats):
        started = time.perf_counter()
        records = len(hunk_provenance._write_record_index(root))
        times.append(time.perf_counter() - started)
        started = time.perf_counter()
        sibling_claims.halted_records(root, None, [PATH])
        walks.append(time.perf_counter() - started)
    base = record_dir(root, "x").parent
    return {
        "scan_median_s": round(statistics.median(times), 4), "scan_min_s": round(min(times), 4),
        "scan_max_s": round(max(times), 4), "repeats": repeats, "records_read": records,
        "halted_walk_median_s": round(statistics.median(walks), 4),
        "record_dirs": sum(1 for _ in base.iterdir()) if base.is_dir() else 0,
    }


@contextlib.contextmanager
def _case_dir() -> Iterator[Path]:
    root = mkdtemp_for_clone(Path(__file__).resolve().parents[2], prefix="erh-").resolve()
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


def run_case(exe: str, case: str, env: Optional[dict] = None) -> dict:
    """One case's printed line: `case`, `ok`, the reply's `peer_hunks` for the file and, when failed, why."""
    line: dict = {"case": case, "path": PATH, "ok": False}
    try:
        with _case_dir() as root:
            own_run, peer_run = build_case(root, case)
            reply = _invoke(exe, root, "dispatch.measured_rev", {"run_id": own_run, "paths": [PATH]}, env)
            if "refused" in reply or "blobs" not in reply:
                raise ReplayError(f"measured_rev refused: {reply.get('error') or reply}")
            entry = (reply.get("peer_hunks") or {}).get(PATH)
            line["peer_run"] = peer_run
            line["peer_hunks"] = entry
            if case in LIVE_PEER_CASES:
                _judge_live_peer(root, reply, entry, peer_run, LIVE_PEER_CASES[case][1], line)
                return line
            if case != "genuine-halted":
                line["ok"] = entry is None
                return line
            if not entry or entry.get("owner") != peer_run:
                line["error"] = "the halted holder of the in-tree hunk is not named as owner"
                return line
            text = _overlay_text(root, reply)
            line["overlay"] = text
            line["ok"] = RELEASE_OP in text and peer_run in text
    except (ReplayError, OSError, subprocess.SubprocessError) as exc:
        line["error"] = str(exc)
    return line


def _run_cases(exe: str, env: Optional[dict] = None, route: Optional[str] = None) -> bool:
    """Run and print every case; `route` labels the lines with the route asked for."""
    passed = True
    for case in CASES:
        line = run_case(exe, case, env)
        if route:
            line["route"] = route
        print(json.dumps(line))
        passed = passed and line["ok"]
    return passed


def _replay_installed(exe: str) -> int:
    """Measure the engine `coordinator-invoke` serves; non-zero when it reports no engine sha."""
    sha = None
    try:
        drift = _invoke(exe, Path.cwd(), "engine.drift", {})
        sha = drift.get("running_sha")
        print(json.dumps({"engine_sha": sha, "engine_head": drift.get("engine_head")}))
    except ReplayError as exc:
        print(json.dumps({"engine_sha": None, "error": str(exc)}))
    passed = _run_cases(exe)
    return 0 if passed and sha else 1


def _pin_cold_route(source: Path, clone: Path, env: dict) -> dict:
    """`env` with the door's cold fallback pinned to `clone`; unpinned, a missed warm call is answered by the
    published engine. The clone needs the engine-root shim the cold CLI resolves through."""
    shim = Path("coordinator") / "lib" / "resolve-agent-klabauter"
    shutil.copytree(source / shim, clone / shim)
    return {**env, "COORDINATOR_ENGINE_ROOT": str(clone)}


def _replay_tree(exe: str) -> int:
    """Measure this tree's code, served by a warm engine (or its cold fallback) from a stamped clone of it."""
    from coordinator_core.benchmarks import isolated_clone

    source = Path(__file__).resolve().parents[2]
    try:
        with isolated_clone.booted_warm_engine(
            source, prefix="ended-run-engine-", entrypoint="coordinator-invoke", label="ended-run-hunk-owner-replay",
        ) as (clone, _pid, env):
            # Read from the stamp: engine.drift walks up from the clone and reports this repository.
            stamp = (clone / "coordinator_core" / "_engine_stamp").read_text(encoding="utf-8").strip()
            print(json.dumps({"engine_sha": stamp or None}))
            pinned = _pin_cold_route(source, clone, env)
            warm_passed = _run_cases(exe, pinned, "warm")
            cold_passed = _run_cases(exe, {**pinned, "COORDINATOR_WARM": "0"}, "cold")
            passed = warm_passed and cold_passed
    except (RuntimeError, OSError) as exc:
        print(json.dumps({"engine_sha": None, "error": f"isolated engine failed: {type(exc).__name__}: {exc}"}))
        return 1
    return 0 if passed and stamp else 1


def main(argv: Optional[list[str]] = None) -> int:
    declare_benchmark_origin()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--engine-from-tree", action="store_true",
        help="measure this working tree through a stamped clone instead of the published engine",
    )
    parser.add_argument(
        "--scan-cost", action="store_true",
        help="time the whole-tree record scan of the repository this is run from, with this tree's code; no case runs",
    )
    args = parser.parse_args(argv)
    if args.scan_cost:
        try:
            top = Path(_git(Path.cwd(), "rev-parse", "--show-toplevel"))
            print(json.dumps(scan_cost(top)))
        except (ReplayError, OSError, subprocess.SubprocessError) as exc:
            print(json.dumps({"error": f"scan cost not measured: {exc}"}))
            return 1
        return 0
    exe = shutil.which("coordinator-invoke")
    if exe is None:
        print(json.dumps({"error": "coordinator-invoke is not on PATH; the replay did not run"}))
        return 1
    # The live-peer cases mint run tokens here and the called engine reads them: both share one home of their own.
    home = mkdtemp_for_clone(Path(__file__).resolve().parents[2], prefix="ended-run-home-")
    try:
        with fixture_settings_home(home):
            return _replay_tree(exe) if args.engine_from_tree else _replay_installed(exe)
    finally:
        rmtree_or_raise(home, label="ended-run-hunk-owner-replay home")


if __name__ == "__main__":
    sys.exit(main())
