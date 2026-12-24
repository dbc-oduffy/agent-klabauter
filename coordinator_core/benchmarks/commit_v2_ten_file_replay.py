"""Replay the reported ten-file prefer-staged `ceremony.commit_v2` in a hard-linked clone.

    python -m coordinator_core.benchmarks.commit_v2_ten_file_replay --json

Clones `--repo` under `paths.scratch_root` (objects hard-linked), checks out `--base` on a scratch branch, stages the ten
files `--base..--target` changes, then runs the gate check (per-gate rows) and the real commit, each
in its own fresh process. Nothing is written to `--repo`. `--door live` commits through the installed
warm engine instead (no gate rows); `--engine-ref` runs the handler from an archive of that ref of
this checkout. `process_ms` is own plus child CPU, null on Windows; a gate row's is own CPU only.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import Callable, cast

from coordinator_core.benchmarks import declare_benchmark_origin, fixture_settings_home
from coordinator_core.benchmarks.commit_v2_dirty_tree_scaling import resolve_scratch_root
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.git.run import run_git
from coordinator_core.ipc import DISPATCH_TIMEOUT_SECS

ENGINE_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BASE = "d867818c154ca74ed1b16cecbfd60b443ca7956c"
DEFAULT_TARGET = "9d1f3cd3ef2fb7c417d5b8148b529bf366b06491"
PATH_COUNT = 10
SELF = "ten-file-replay-0001"
_SESSION_KEYS = ("CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID")
_MARK = "@@replay@@"
_CHILD_TIMEOUT_SECS = 600

_CHILD = f"""
import json, os, sys, time
from pathlib import Path
from coordinator_core.ops.ceremony import commit_gates, commit_v2
from coordinator_core.telemetry import spawn_counter

def cpu():
    t = os.times()
    return t.user + t.system + t.children_user + t.children_system

params = json.loads(sys.stdin.read())
w, c, s = time.perf_counter(), cpu(), spawn_counter.spawn_count()
reply = commit_v2._handler(params, repo_root=Path(sys.argv[1]))
print({_MARK!r} + json.dumps({{
    "reply": reply,
    "wall_s": time.perf_counter() - w,
    "process_ms": None if os.name == "nt" else round((cpu() - c) * 1000.0, 3),
    "spawns": spawn_counter.spawn_count() - s,
    "engine_path": commit_gates.__file__,
}}, default=str))
"""


def _git(repo: Path, *args: str, binary: bool = False) -> "str | bytes":
    result = run_git(list(args), cwd=str(repo), bulk=True, binary=binary)
    if result.returncode != 0:
        reason = "timed out" if result.timed_out else f"rc={result.returncode}"
        raise RuntimeError(f"git {' '.join(args)} failed ({reason}): {result.stderr!r}")
    return result.stdout_bytes if binary else result.stdout


def _changed_paths(repo: Path, base: str, target: str) -> list[str]:
    fields = cast(str, _git(repo, "diff", "--name-status", "--no-renames", "-z", base, target)).split("\0")
    pairs = list(zip(fields[0::2], fields[1::2]))
    if len(pairs) != PATH_COUNT or any(status not in ("A", "M") for status, _ in pairs):
        raise RuntimeError(f"expected exactly {PATH_COUNT} added or modified paths, got {pairs}")
    return [path for _, path in pairs]


def _link_objects(source_git: Path, clone_git: Path) -> None:
    """Hard-link every object file of `source_git` into `clone_git`, keeping the pack layout.

    Not `git clone --local`: it ignores `--local` for a shallow source and writes one new pack.
    """
    objects = source_git / "objects"
    for folder, _, names in os.walk(objects):
        dest = clone_git / "objects" / Path(folder).relative_to(objects)
        dest.mkdir(parents=True, exist_ok=True)
        for name in names:
            if name.startswith("tmp_"):
                continue
            try:
                os.link(os.path.join(folder, name), dest / name)
            except (FileNotFoundError, FileExistsError):
                continue
            except OSError as exc:
                raise RuntimeError(
                    f"cannot hard-link {objects} into {dest}: paths.scratch_root must be on the same volume ({exc})"
                ) from exc
    if (source_git / "shallow").exists():
        shutil.copyfile(source_git / "shallow", clone_git / "shallow")


def build_clone(source: Path, work: Path, base: str, target: str, paths: list[str]) -> Path:
    """A remoteless repository under `work` sharing `source`'s objects, at `base` with `target`'s
    `paths` staged."""
    clone = work / "clone"
    _git(work, "init", "-q", str(clone))
    _link_objects(resolve_git_common_dir(source), clone / ".git")
    for key, value in (
        ("user.name", "replay"),
        ("user.email", "replay@example.com"),
        ("commit.gpgsign", "false"),
        ("core.autocrlf", "false"),
    ):
        _git(clone, "config", key, value)
    _git(clone, "checkout", "-q", "-B", "ten-file-replay", base)
    for rel in paths:
        out = clone / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(cast(bytes, _git(clone, "cat-file", "blob", f"{target}:{rel}", binary=True)))
    _git(clone, "add", "-f", "--", *paths)
    return clone


def archive_engine(ref: str, work: Path) -> Path:
    """This checkout's tree at `ref`, extracted under `work`."""
    tar, root = work / "engine.tar", work / "engine"
    _git(ENGINE_ROOT, "archive", "--format=tar", "-o", str(tar), ref)
    with tarfile.open(tar) as bundle:
        bundle.extractall(root, **({"filter": "data"} if hasattr(tarfile, "data_filter") else {}))
    tar.unlink()
    return root


def _child_env(engine: Path) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in _SESSION_KEYS}
    env["COORDINATOR_SESSION_ID"] = SELF
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(engine), env.get("PYTHONPATH")]))
    return env


def _run_handler(engine: Path, clone: Path, params: dict) -> dict:
    proc = subprocess.run(
        [sys.executable, "-c", _CHILD, str(clone / ".git")],
        cwd=str(engine), env=_child_env(engine), input=json.dumps(params),
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=_CHILD_TIMEOUT_SECS, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    for line in proc.stdout.splitlines():
        if line.startswith(_MARK):
            return json.loads(line[len(_MARK):])
    raise RuntimeError(f"handler process rc={proc.returncode}: {proc.stderr[-2000:]}")


def _run_live(clone: Path, work: Path, params: dict) -> dict:
    home = os.environ.get("COORDINATOR_SETTINGS_HOME") or str(Path.home() / ".agent-coordinator-settings")
    door = shutil.which("coordinator-invoke", path=str(Path(home) / "bin"))
    if door is None:
        raise RuntimeError(f"coordinator-invoke is not installed under {home}")
    params_file = work / "params.json"
    params_file.write_text(json.dumps(params), encoding="utf-8")
    start = time.perf_counter()
    proc = subprocess.run(
        [door, "ceremony.commit_v2", "--repo", str(clone), "--params-file", str(params_file), "--bare"],
        cwd=str(clone), env={**os.environ, "COORDINATOR_SESSION_ID": SELF},
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=_CHILD_TIMEOUT_SECS, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    wall = time.perf_counter() - start
    try:
        reply = json.loads(proc.stdout)
    except ValueError:
        reply = {"committed": False, "sha": None, "error": f"rc={proc.returncode}: {proc.stderr[-2000:]}"}
    return {"reply": reply, "wall_s": wall, "process_ms": None, "spawns": None, "engine_path": None}


def _remove_tree(path: Path, source_objects: Path) -> None:
    def _writable(func: Callable[[str], object], target: str, _exc: object) -> None:
        with contextlib.suppress(OSError):
            mode = os.stat(target).st_mode
            os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
            func(target)
            linked = path / "clone" / ".git" / "objects"
            if Path(target).is_relative_to(linked):
                # invariant: a hard link shares its mode with the source object, so put it back.
                os.chmod(source_objects / Path(target).relative_to(linked), mode)

    hook = "onexc" if sys.version_info >= (3, 12) else "onerror"
    shutil.rmtree(path, **{hook: _writable})


def run(args: argparse.Namespace) -> dict:
    """One replay; returns the report object `--json` prints."""
    from coordinator_core.session import core as session_core
    from coordinator_core.temp_layout import mkdtemp_in

    source = Path(args.repo).resolve()
    paths = _changed_paths(source, args.base, args.target)
    # Resolved before `fixture_settings_home`, which hides the configured scratch root.
    scratch = resolve_scratch_root()
    scratch.mkdir(parents=True, exist_ok=True)
    work = mkdtemp_in("commit-v2-ten-file-", scratch)
    live = args.door == "live"
    try:
        clone = build_clone(source, work, args.base, args.target, paths)
        engine = archive_engine(args.engine_ref, work) if args.engine_ref and not live else ENGINE_ROOT
        params = {
            "paths": paths,
            "prefer_staged": paths,
            "message": f"ten-file replay\n\nSession-Id: {SELF}\n",
        }
        packs = len(list((clone / ".git" / "objects" / "pack").glob("*.pack")))
        saved = {k: os.environ.get(k) for k in ("COORDINATOR_SESSION_ID", *_SESSION_KEYS)}
        with contextlib.nullcontext() if live else fixture_settings_home(work):
            try:
                os.environ["COORDINATOR_SESSION_ID"] = SELF
                for key in _SESSION_KEYS:
                    os.environ.pop(key, None)
                session_core.init(SELF, cwd=str(clone))
                check = None if live else _run_handler(engine, clone, {**params, "gate_check": True})["reply"]
                landed = _run_live(clone, work, params) if live else _run_handler(engine, clone, params)
            finally:
                for key, value in saved.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value
    finally:
        _remove_tree(work, resolve_git_common_dir(source) / "objects")

    reply = landed["reply"]
    advisories = [*((check or {}).get("advisories") or ()), *(reply.get("warnings") or ())]
    for label, text in (
        ("gate check", (check or {}).get("refusal") or (check or {}).get("error")),
        ("commit", reply.get("error")),
    ):
        if text:
            advisories.append(f"{label}: {text}")
    rows = (check or {}).get("gates")
    return {
        "committed": bool(reply.get("committed")),
        "sha": reply.get("sha"),
        "wall_s": round(landed["wall_s"], 3),
        "budget_s": DISPATCH_TIMEOUT_SECS,
        "process_ms": landed["process_ms"],
        "spawns": landed["spawns"],
        "engine_path": landed["engine_path"],
        "advisories": list(dict.fromkeys(advisories)),
        "packs": packs,
        "gates": None if rows is None else [
            {k: row.get(k) for k in ("gate", "process_ms", "wall_ms", "spawns")} for row in rows
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--door", choices=("handler", "live"), default="handler")
    parser.add_argument("--engine-ref")
    parser.add_argument("--repo", default=str(ENGINE_ROOT))
    parser.add_argument("--base", default=DEFAULT_BASE)
    parser.add_argument("--target", default=DEFAULT_TARGET)
    args = parser.parse_args(argv)
    if args.door == "live" and args.engine_ref:
        parser.error("--engine-ref applies to --door handler only")
    result = run(args)
    if args.json:
        print(json.dumps(result))
    else:
        for key, value in result.items():
            print(f"{key}: {value}")
    return 0 if result["committed"] else 1


if __name__ == "__main__":
    declare_benchmark_origin()
    raise SystemExit(main())
