"""Live-path replay of the fleet-wide memo claim: two boxes 56 seconds apart, then a host-gone takeover.

Builds a bare remote, two clones and two settings homes (distinct ``box.json``) under ``paths.scratch_root``;
drives the installed ``coordinator-invoke memo.transition`` (verb=claim) from clone A, sleeps ``--gap-seconds``,
claims the same memo from clone B, then takes the claim over on box A through the installed
``session-claim-cli take-over-claim memo`` after registering A's host binding as gone.

Prints ``second-claim: refused holder=<sid> box=<box> claim_sha=<sha>`` and ``takeover: granted basis=host-gone``;
exit 0 when both hold. ``--base-line`` replays the same two claims in-process with the fleet gate stubbed to
admit, printing ``base-line: both-admitted`` (the pre-fix behaviour). ``--reject-claim-writes`` hides the claim refs
on the remote's receive side and expects ``claim: refused policy=...`` for both boxes with zero durable claim commits.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from coordinator_core.git.run import GitResult, run_git  # noqa: E402

_ENGINE_ROOT = Path(__file__).resolve().parents[2]
_USE_INSTALLED = False
_TREE_CLI_BRIDGE = (
    "import importlib,runpy,sys;root=sys.argv.pop(1);sys.path[:0]=[root+'/coordinator/bin',root];"
    "import lib,cc_invoke as c;c.require_dispatch_engine_on_path=lambda:root;"
    "c.require_dispatch_module=importlib.import_module;"
    "sys.argv=['session-claim-cli']+sys.argv[1:];"
    "runpy.run_path(root+'/coordinator/bin/session-claim-cli.py',run_name='__main__')"
)
_SCRATCH_KEY = "paths.scratch_root"
_BRANCH = "replay-work"
_MEMO_REL = "state/cross-repo/inbox/2026-12-04-replay-memo.md"
_MEMO_TEXT = "---\nkind: fyi\nstatus: open\nfrom: sender-session\nsummary: Replay memo.\ncreated: 2026-12-04\n---\nbody\n"
_NO_CONSOLE = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class ReplayRefused(RuntimeError):
    """A precondition the replay needs is missing; the message names it."""


def _scratch_root() -> Path:
    from coordinator_core import run_scratch

    value = run_scratch.configured(_SCRATCH_KEY)
    if not value:
        raise ReplayRefused(f"settings-home key {_SCRATCH_KEY} is not set; set it (python scripts/setup.py) and rerun")
    return Path(value)


def _run(argv, *, cwd=None, env=None, check=True) -> subprocess.CompletedProcess:
    res = subprocess.run(
        [str(a) for a in argv],
        cwd=str(cwd) if cwd else None,
        env=env,
        capture_output=True,
        text=True,
        creationflags=_NO_CONSOLE,
    )
    if check and res.returncode != 0:
        raise RuntimeError(f"{argv!r} exited {res.returncode}: {res.stderr.strip() or res.stdout.strip()}")
    return res


def _git_env() -> dict:
    env = dict(os.environ)
    env.update(
        GIT_AUTHOR_NAME="replay",
        GIT_AUTHOR_EMAIL="replay@localhost",
        GIT_COMMITTER_NAME="replay",
        GIT_COMMITTER_EMAIL="replay@localhost",
    )
    return env


def _git(cwd, *args, check=True) -> GitResult:
    res = run_git(list(args), cwd=str(cwd), env=_git_env(), bulk=True)
    if check and res.returncode != 0:
        raise RuntimeError(f"git {args!r} exited {res.returncode}: {res.stderr.strip() or res.stdout.strip()}")
    return res


def _build_fixture(root: Path) -> dict:
    """Bare remote, clones A and B on a tracked work branch, two settings homes with distinct box ids."""
    remote = root / "remote.git"
    seed = root / "seed"
    _git(root, "init", "--bare", "--quiet", str(remote))
    seed.mkdir()
    _git(seed, "init", "--quiet", "-b", _BRANCH)
    memo = seed / _MEMO_REL
    memo.parent.mkdir(parents=True)
    memo.write_text(_MEMO_TEXT, encoding="utf-8")
    _git(seed, "add", _MEMO_REL)
    _git(seed, "commit", "--quiet", "-m", "seed memo")
    _git(seed, "remote", "add", "origin", str(remote))
    _git(seed, "push", "--quiet", "origin", _BRANCH)
    fixture = {"remote": remote}
    for tag in ("a", "b"):
        clone = root / f"clone-{tag}"
        _git(root, "clone", "--quiet", "-b", _BRANCH, str(remote), str(clone))
        home = root / f"home-{tag}"
        box_dir = home / "state" / "group-em"
        box_dir.mkdir(parents=True)
        box_id = f"box-replay{tag}{uuid.uuid4().hex[:4]}"
        (box_dir / "box.json").write_text(json.dumps({"schema_version": 1, "box_id": box_id, "minted_at": time.time()}), encoding="utf-8")
        fixture[tag] = {"clone": clone, "home": home, "box": box_id, "sid": str(uuid.uuid4())}
    return fixture


def _installed(name: str) -> Path:
    from coordinator_core._settings_home import settings_home

    for candidate in (settings_home() / "bin" / name, settings_home() / "bin" / f"{name}.cmd"):
        if candidate.is_file():
            return candidate
    raise ReplayRefused(f"installed {name} not found under {settings_home() / 'bin'}; run the installer")


def _box_env(box: dict, session_id: str) -> dict:
    env = dict(os.environ)
    env["COORDINATOR_SETTINGS_HOME"] = str(box["home"])
    env["COORDINATOR_SESSION_ID"] = session_id
    env["COORDINATOR_ENGINE_ROOT"] = str(_ENGINE_ROOT)
    env["COORDINATOR_WARM"] = "0"
    env.pop("CLAUDE_HOME", None)
    return env


def _invoke_claim(box: dict, session_id: str) -> tuple[float, dict]:
    params = {"verb": "claim", "memo": _MEMO_REL, "cwd": str(box["clone"]), "session_id": session_id}
    started = time.perf_counter()
    if _USE_INSTALLED:
        argv = [_installed("coordinator-invoke"), "memo.transition", json.dumps(params)]
    else:
        argv = [sys.executable, "-m", "coordinator_core.invoke", "memo.transition", json.dumps(params), "--repo", box["clone"], "--allow-unstamped-dispatch"]
    res = _run(
        argv,
        cwd=_ENGINE_ROOT if not _USE_INSTALLED else box["clone"],
        env=_box_env(box, session_id),
        check=False,
    )
    elapsed = time.perf_counter() - started
    text = (res.stdout or "").strip()
    reply: dict = {}
    for candidate in (text, *reversed(text.splitlines())):
        try:
            parsed = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            reply = parsed.get("result", parsed) if isinstance(parsed.get("result", parsed), dict) else parsed
            break
    if not reply:
        reply = {"exit_code": res.returncode, "message": (res.stderr or text).strip()}
    return elapsed, reply


def _register_gone_binding(box: dict, session_id: str) -> None:
    """A well-formed host binding for ``session_id`` whose pid has exited, in box A's settings home."""
    child = subprocess.Popen(
        [sys.executable, "-c", "pass"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=_NO_CONSOLE,
    )
    child.wait()
    folder = Path(box["home"]) / "host-sessions" / "codex"
    folder.mkdir(parents=True, exist_ok=True)
    row = {
        "schema_version": 1,
        "provider": "codex",
        "session_id": session_id,
        "pid": child.pid,
        "start_epoch": int(time.time()) - 3600,
        "cwd": str(box["clone"]),
    }
    (folder / f"{session_id}.json").write_text(json.dumps(row), encoding="utf-8")


def _takeover(box: dict, new_sid: str, justification: str) -> subprocess.CompletedProcess:
    tail = ["take-over-claim", "memo", Path(_MEMO_REL).name, "--justification", justification, str(box["clone"])]
    if _USE_INSTALLED:
        argv = [_installed("session-claim-cli"), *tail]
    else:
        argv = [sys.executable, "-c", _TREE_CLI_BRIDGE, str(_ENGINE_ROOT), *tail]
    return _run(
        argv,
        cwd=box["clone"],
        env=_box_env(box, new_sid),
        check=False,
    )


def _ref_holder(fixture: dict) -> dict:
    """The claim ref on the remote read directly: ``{oid, session_id, box_id}``."""
    ref = "refs/coordinator/memo-claims/" + Path(_MEMO_REL).name
    oid = _git(fixture["remote"], "rev-parse", ref).stdout.strip()
    data = json.loads(_git(fixture["remote"], "cat-file", "-p", f"{oid}:claim.json").stdout)
    return {"oid": oid, "session_id": data.get("session_id"), "box_id": data.get("box_id")}


def _replay_base_line(fixture: dict) -> int:
    """Both claims in-process with the fleet gate stubbed to admit: the pre-fix behaviour."""
    from coordinator_core.ops import memo_transition
    from coordinator_core.session import fleet_memo_claim

    real = fleet_memo_claim.acquire
    fleet_memo_claim.acquire = lambda *a, **k: fleet_memo_claim.FleetClaim(admitted=True)
    try:
        replies = [
            memo_transition._claim(_MEMO_REL, fixture[t]["sid"], time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), cwd=str(fixture[t]["clone"]))
            for t in ("a", "b")
        ]
    finally:
        fleet_memo_claim.acquire = real
    both = all(r.get("exit_code") == 0 and r.get("applied") for r in replies)
    print(f"base-line: {'both-admitted' if both else 'not-both-admitted'} replies={[r.get('exit_code') for r in replies]}")
    return 0 if both else 1


def _replay_live(fixture: dict, gap_seconds: float) -> int:
    a, b = fixture["a"], fixture["b"]
    ok = True
    t_a, reply_a = _invoke_claim(a, a["sid"])
    if reply_a.get("exit_code") != 0:
        print(f"first-claim: unexpected refusal: {reply_a.get('error') or reply_a.get('message')}")
        return 1
    holder = _ref_holder(fixture)
    print(f"first-claim: admitted holder={holder['session_id']} box={holder['box_id']} claim_sha={holder['oid']} wall={t_a:.2f}s")
    time.sleep(gap_seconds)
    t_b, reply_b = _invoke_claim(b, b["sid"])
    message = str(reply_b.get("error") or reply_b.get("message") or "")
    named = {k: v in message for k, v in (("holder", a["sid"]), ("box", a["box"]), ("claim_sha", holder["oid"]))}
    if reply_b.get("exit_code") == 1 and all(named.values()) and re.search(r"take-over-claim memo", message):
        print(f"second-claim: refused holder={a['sid']} box={a['box']} claim_sha={holder['oid']} wall={t_b:.2f}s")
    else:
        print(f"second-claim: NOT refused as required exit_code={reply_b.get('exit_code')} named={named} message={message!r}")
        ok = False
    no_witness = _takeover(a, str(uuid.uuid4()), "replay: no witness yet")
    if no_witness.returncode == 0:
        print("takeover: granted without a host-gone witness (must refuse)")
        ok = False
    _register_gone_binding(a, a["sid"])
    new_sid = str(uuid.uuid4())
    granted = _takeover(a, new_sid, "replay: holder host recorded gone")
    after = _ref_holder(fixture)
    if granted.returncode == 0 and after["session_id"] == new_sid and after["oid"] != holder["oid"]:
        print(f"takeover: granted basis=host-gone holder={new_sid} box={after['box_id']} claim_sha={after['oid']}")
    else:
        print(f"takeover: NOT granted rc={granted.returncode} stderr={granted.stderr.strip()!r} ref_holder={after}")
        ok = False
    return 0 if ok else 1


def _replay_reject_claim_writes(fixture: dict) -> int:
    """The remote hides the claim refs on receive: each claim is a typed policy refusal and leaves no durable claim commit."""
    _git(fixture["remote"], "config", "receive.hideRefs", "refs/coordinator/memo-claims")
    ok = True
    for tag in ("a", "b"):
        box = fixture[tag]
        before = _git(box["clone"], "rev-parse", "HEAD").stdout.strip()
        _, reply = _invoke_claim(box, box["sid"])
        message = str(reply.get("error") or reply.get("message") or "")
        policy = re.search(r"ref policy[^\n]*", message)
        unavailable = "fleet_check: unavailable" in message or str(reply.get("fleet_check", "")).startswith("unavailable")
        if reply.get("exit_code") == 1 and policy and not unavailable:
            print(f"claim: refused policy={policy.group(0).strip()} box={box['box']}")
        else:
            print(f"claim: NOT refused by policy box={box['box']} exit_code={reply.get('exit_code')} message={message!r}")
            ok = False
        after = _git(box["clone"], "rev-parse", "HEAD").stdout.strip()
        ahead = _git(box["clone"], "rev-list", "--count", f"origin/{_BRANCH}..HEAD").stdout.strip()
        memo_text = (Path(box["clone"]) / _MEMO_REL).read_text(encoding="utf-8")
        if after != before or ahead != "0" or memo_text != _MEMO_TEXT:
            print(f"durable-claim-commits: found box={box['box']} head_moved={after != before} ahead={ahead}")
            ok = False
        else:
            print(f"durable-claim-commits: 0 box={box['box']}")
    return 0 if ok else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--gap-seconds", type=float, default=56.0, help="delay between the two box claims (default 56)")
    parser.add_argument("--base-line", action="store_true", help="replay with the fleet gate stubbed to admit (pre-fix behaviour)")
    parser.add_argument(
        "--reject-claim-writes",
        action="store_true",
        help="remote sets receive.hideRefs=refs/coordinator/memo-claims; both claims must be policy refusals with zero durable claim commits",
    )
    parser.add_argument("--keep", action="store_true", help="leave the scratch directory in place")
    parser.add_argument(
        "--installed",
        action="store_true",
        help="drive the installed coordinator-invoke and session-claim-cli (the published engine) instead of this tree",
    )
    args = parser.parse_args(argv)
    global _USE_INSTALLED
    _USE_INSTALLED = args.installed
    try:
        scratch = _scratch_root()
    except ReplayRefused as exc:
        print(f"fleet_memo_claim_replay: refused: {exc}", file=sys.stderr)
        return 2
    root = scratch / f"fleet-memo-claim-replay.{os.getpid()}"
    from coordinator_core.run_scratch import ensure_root_entry

    if root.exists():
        raise FileExistsError(str(root))
    ensure_root_entry(root, "benchmarks.fleet_memo_claim_replay", process_bound=True)
    try:
        fixture = _build_fixture(root)
        if args.reject_claim_writes:
            return _replay_reject_claim_writes(fixture)
        return _replay_base_line(fixture) if args.base_line else _replay_live(fixture, args.gap_seconds)
    except ReplayRefused as exc:
        print(f"fleet_memo_claim_replay: refused: {exc}", file=sys.stderr)
        return 2
    finally:
        if not args.keep:
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    from coordinator_core.benchmarks import declare_benchmark_origin

    declare_benchmark_origin()
    sys.exit(main())
