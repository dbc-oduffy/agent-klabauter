"""A detached job that runs a falsifier and records the commit and blob ids it judged.

The job lives in one file, ``falsifier-run.json``, in a directory the caller names. ``start`` writes it
as ``running`` and launches this file's ``main``; a finished job has ``state: done`` with ``how``,
``kind``, ``ran``, ``exit_code``, ``output``, ``started_at``, ``elapsed_secs``, ``commit`` and
``blobs``. A replaced job's process writes nothing more (each job carries a ``token``).

The ``then`` step is ``{"module", "function", "run_id"?, "args"?}``; ``main`` calls
``function(root, *args, job)``, where ``args`` defaults to ``[run_id]``. ``job`` carries ``job_dir``
and ``token`` for ``amend``.

Invariant: an unreadable file, an uncomputable blob id or a job that died is indeterminate, never a match.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Iterator, Mapping, Optional, Sequence

from coordinator_core.execute_plan_assemble.falsifier_run import run_recorded_falsifier
from coordinator_core.git import git_state
from coordinator_core.ops import engine_children
from coordinator_core.ops.dispatch_emit import kept_work

JOB_FILE = "falsifier-run.json"
_LOCK_FILE = "falsifier-run.lock"
_STDERR_FILE = "falsifier-job.stderr.log"

CLOSE_JOB_WAIT_S = 120.0
_CLOSE_JOB_POLL_S = 0.5
#: A launched job has no pid until its ``main`` runs; it counts as live this long.
_LAUNCH_GRACE_S = 60.0
_LOCK_STALE_S = 30.0
_LOCK_WAIT_S = 45.0

_CHANGED_WHILE_RUNNING = "declared paths changed while the falsifier ran"
_DIED_TWICE = "the falsifier job died twice without a result"


class BindingError(RuntimeError):
    """A declared path whose blob id cannot be computed."""


# -- declared paths and binding ----------------------------------------------------------------


def _rel(root: Path, value: object) -> Optional[str]:
    """`value` as a repo-relative posix path inside `root`, else None."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("\\", "/")
    if os.path.isabs(text):
        try:
            text = Path(text).resolve().relative_to(Path(root).resolve()).as_posix()
        except (OSError, ValueError):
            return None
    path = PurePosixPath(text)
    if ".." in path.parts or not path.parts or path.parts[0].endswith(":"):
        return None
    return path.as_posix()


def _strings(value: object) -> list:
    return [v for v in value if isinstance(v, str)] if isinstance(value, (list, tuple)) else []


def _manifest(root: Path, run_id: Optional[str]) -> Optional[dict]:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    if not run_id:
        return None
    try:
        doc = json.loads((record_dir(root, run_id) / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def declared_paths(root: Path, run_id: Optional[str], plan_rel: Optional[str]) -> list[str]:
    """The sorted repo-relative paths a falsifier result is bound to.

    From the run's ``manifest.json``: every row's ``writes``, plus ``review_declared_paths`` and
    ``doc_writes``; with no manifest, the ``writes`` of the plan's spine rows. A row's ``writes_under``
    (or a directory write) adds the tracked files under it. The plan and its sizing are left out: the
    close writes both."""
    root = Path(root)
    plan = _rel(root, plan_rel)
    text = ""
    if plan:
        try:
            text = (root / plan).read_text(encoding="utf-8").replace("\r\n", "\n")
        except (OSError, ValueError):
            text = ""

    manifest = _manifest(root, run_id)
    if manifest is not None:
        rows = manifest.get("rows") or []
        files = _strings(manifest.get("review_declared_paths")) + _strings(manifest.get("doc_writes"))
    else:
        from coordinator_core.ops.dispatch_emit.spine_read import load_rows_memo

        rows = load_rows_memo(text).rows if text else []
        files = []
    under: list = []
    for row in rows or []:
        if isinstance(row, dict):
            files += _strings(row.get("writes"))
            under += _strings(row.get("writes_under"))

    out: set = set()
    for value in files:
        rel = _rel(root, value)
        if rel is None:
            continue
        if value.rstrip().endswith(("/", "\\")) or (root / rel).is_dir():
            under.append(rel)
        else:
            out.add(rel)
    prefixes = tuple(p + "/" for p in (_rel(root, v) for v in under) if p)
    if prefixes:
        out.update(p for p in git_state.read_index_paths(root) if p.startswith(prefixes))

    out.discard(plan)
    out.discard(_rel(root, _sizing_of(text)))
    return sorted(out)


def _sizing_of(plan_text: str) -> Optional[str]:
    from coordinator_core.frontmatter.primitives import read_fm_field_unquoted, split_frontmatter

    split = split_frontmatter(plan_text) if plan_text else None
    return read_fm_field_unquoted(split.fm_text, "sizing_object") if split else None


def _blob(root: Path, rel: str) -> Optional[str]:
    path = root / rel
    try:
        if path.is_symlink():
            return kept_work.blob_sha(os.fsencode(os.readlink(path)))
        data = path.read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        raise BindingError(f"cannot read {rel}: {type(exc).__name__}") from exc
    try:
        form = kept_work.checkin_form(root, rel, data)
    except Exception as exc:  # noqa: BLE001 -- any conversion failure is indeterminate
        raise BindingError(f"cannot compute the blob id of {rel}: {type(exc).__name__}") from exc
    if form is None:
        raise BindingError(f"cannot compute the blob id of {rel}: its check-in conversion is refused")
    return kept_work.blob_sha(form)


def binding(root: Path, paths: Sequence[str]) -> dict:
    """``{commit, blobs}``: HEAD, and each path's git blob id in check-in form (None when absent).
    Raises ``BindingError`` for a path whose id cannot be computed."""
    root = Path(root)
    return {
        "commit": git_state.head_sha(root, fresh=True),
        "blobs": {rel: _blob(root, rel) for rel in sorted(paths)},
    }


def stale_reason(root: Path, result: object, how: str, paths: Sequence[str]) -> Optional[str]:
    """None when `result` still binds to the tree, else a sentence naming the first difference.
    A moved HEAD counts only when there are no declared paths."""
    if not isinstance(result, Mapping):
        return "there is no stored falsifier result"
    if result.get("how") != how:
        return "the falsifier command changed since it ran"
    commit, blobs = result.get("commit"), result.get("blobs")
    if not isinstance(commit, str) or not isinstance(blobs, Mapping):
        return "the stored falsifier result records no commit or blob ids"
    differing = sorted(set(blobs) ^ set(paths))
    if differing:
        return f"the set of declared paths changed since the falsifier ran (first: {differing[0]})"
    try:
        now = binding(root, paths)
    except BindingError as exc:
        return str(exc)
    for rel, sha in now["blobs"].items():
        if blobs[rel] != sha:
            return f"declared path {rel} changed since the falsifier ran"
    if not paths and now["commit"] != commit:
        return "HEAD moved since the falsifier ran and the run declares no paths"
    return None


# -- the job file ------------------------------------------------------------------------------


def read(job_dir: Path) -> Optional[dict]:
    """The stored job, None when there is none. An unreadable file reads as a finished indeterminate."""
    path = Path(job_dir) / JOB_FILE
    for attempt in range(5):
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except PermissionError:
            # Windows: a concurrent os.replace briefly refuses the read.
            time.sleep(0.02 * (attempt + 1))
            continue
        except (OSError, ValueError):
            break
        if isinstance(doc, dict) and doc.get("state") in ("running", "done"):
            return doc
        break
    note = "the falsifier job file is unreadable"
    return {"state": "done", "unreadable": True, "ran": False, "exit_code": None, "output": note, "reason": note}


def _write(job_dir: Path, job: Mapping) -> None:
    path = Path(job_dir) / JOB_FILE
    tmp = path.with_name(f"{JOB_FILE}.{os.getpid()}.tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as fh:
        json.dump(job, fh, indent=2, sort_keys=True)
        fh.write("\n")
    for attempt in range(10):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.02 * (attempt + 1))


@contextmanager
def _locked(job_dir: Path) -> Iterator[None]:
    """Exclusive-create lock over the job file; a lock older than `_LOCK_STALE_S` is taken over."""
    lock = Path(job_dir) / _LOCK_FILE
    deadline = time.monotonic() + _LOCK_WAIT_S
    while True:
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
            break
        except (FileExistsError, PermissionError):
            try:
                if time.time() - lock.stat().st_mtime > _LOCK_STALE_S:
                    lock.unlink()
                    continue
            except OSError:
                pass
            if time.monotonic() > deadline:
                raise TimeoutError(f"falsifier job lock held: {lock}")
            time.sleep(0.02)
    try:
        yield
    finally:
        try:
            lock.unlink()
        except FileNotFoundError:
            pass


def amend(job_dir: Path, token: str, fields: Mapping) -> Optional[dict]:
    """Merge `fields` into the job `token` still owns; None, writing nothing, when it was replaced."""
    with _locked(job_dir):
        job = read(job_dir)
        if job is None or job.get("token") != token:
            return None
        job.update(fields)
        _write(job_dir, job)
        return job


# -- start -------------------------------------------------------------------------------------


def _live(job: Mapping) -> bool:
    if job.get("state") != "running":
        return False
    pid, birth = job.get("pid"), job.get("birth")
    if not isinstance(pid, int):
        launched = job.get("launched_at")
        return isinstance(launched, (int, float)) and time.time() - launched < _LAUNCH_GRACE_S
    if not isinstance(birth, (int, float)) or not engine_children._alive(pid):
        return False
    now = engine_children.process_birth(pid)
    return now is not None and abs(now - birth) <= engine_children.BIRTH_TOLERANCE_S


def _same_content(taken: Optional[Mapping], current: Optional[Mapping], paths: Sequence[str]) -> bool:
    if taken is None or current is None:
        return True
    if paths:
        return taken.get("blobs") == current.get("blobs")
    return taken.get("commit") == current.get("commit")


def start(
    root: Path,
    job_dir: Path,
    how: str,
    kind: Optional[str],
    paths: Sequence[str],
    timeout_s: float,
    then: Optional[Mapping],
    dead_job: Optional[Mapping] = None,
) -> dict:
    """Launch the job for `how` over `paths` and return the stored job.

    One job per directory, command and binding: a live one is returned instead. A dead job with no
    result is replaced once; after that the returned job is ``done`` and indeterminate. A ``done``
    return means nothing was launched. ``dead_job`` is the job a sweep found dead: only that one is replaced, its
    deaths count whatever the files say now, and its ``pythonpath`` is kept."""
    root, job_dir = Path(root), Path(job_dir)
    paths = sorted(paths)
    job_dir.mkdir(parents=True, exist_ok=True)
    try:
        current: Optional[dict] = binding(root, paths)
    except BindingError:
        current = None

    with _locked(job_dir):
        held = read(job_dir)
        deaths = 0
        if dead_job is not None:
            if held is None or held.get("token") != dead_job.get("token") or held.get("state") != "running" or _live(held):
                return held or dict(dead_job)
            deaths = int(held.get("deaths") or 0) + 1
        elif held is not None and held.get("how") == how and held.get("paths") == paths:
            # A job that has not taken its binding yet will judge whatever is on disk now.
            if _live(held) and _same_content(held.get("binding"), current, paths):
                return held
            dead = held.get("state") == "running" and not _live(held)
            gave_up = bool(held.get("died_twice"))
            if (dead or gave_up) and _same_content(held.get("binding") or held.get("claimed"), current, paths):
                if gave_up:
                    return held
                deaths = int(held.get("deaths") or 0) + 1
        job = {
            "state": "running",
            "token": uuid.uuid4().hex,
            "how": how,
            "kind": kind,
            "paths": paths,
            "timeout_s": timeout_s,
            "then": dict(then) if then else None,
            "claimed": current,
            "deaths": deaths,
            "launched_at": time.time(),
            "pythonpath": os.environ.get("PYTHONPATH") if dead_job is None else dead_job.get("pythonpath"),
        }
        if deaths > 1:
            job.update(state="done", died_twice=True, ran=False, exit_code=None, output=_DIED_TWICE,
                       reason=_DIED_TWICE, **(current or {}))
        _write(job_dir, job)
    if job["state"] == "done":
        return job
    if not _launch(root, job_dir, job["token"]):
        note = "the falsifier job could not launch"
        failed = amend(job_dir, job["token"], {
            "state": "done", "ran": False, "exit_code": None, "output": note, "reason": note, **(current or {}),
        })
        return failed or job
    return read(job_dir) or job


def restart_dead(root: Path, job_dir: Path) -> Optional[dict]:
    """Pick up a run's job whose process is gone, as after a box restart: the stored job, or None when there is nothing
    to do. The first death starts it again. The second ends it, and a process of its own writes that to the run's close
    record, since that step may wait."""
    job = read(job_dir)
    if job is None or job.get("state") != "running" or _live(job) or not (job.get("then") or {}).get("run_id"):
        return None
    after = start(root, job_dir, job["how"], job.get("kind"), job["paths"], job["timeout_s"], job["then"], dead_job=job)
    if after.get("died_twice"):
        _launch(Path(root), Path(job_dir), after["token"])
    return after


def _launch(root: Path, job_dir: Path, token: str) -> bool:
    from coordinator_core.ops.ceremony.detached_spawn import spawn_detached

    engine = Path(__file__).resolve().parents[3]
    return spawn_detached(
        str(engine),
        str(Path(__file__).resolve()),
        [str(job_dir.resolve()), "--root", str(root.resolve()), "--token", token],
        site_free=True,
        stderr_path=job_dir / _STDERR_FILE,
    )


# -- the job -----------------------------------------------------------------------------------


def _await_close_job(root: Path, run_id: str) -> None:
    """Wait for the landing's close-job record, so the commit recorded is the landed one."""
    from coordinator_core.ops.dispatch_emit.run_close import resolve_close_job_stem

    deadline = time.monotonic() + CLOSE_JOB_WAIT_S
    while resolve_close_job_stem(root, run_id) is None and time.monotonic() < deadline:
        time.sleep(_CLOSE_JOB_POLL_S)


def _indeterminate(note: str) -> dict:
    return {"ran": False, "exit_code": None, "output": note, "reason": note}


def _judge(root: Path, job_dir: Path, job: Mapping) -> Optional[dict]:
    """The result fields, running a second time when the declared paths moved; None when replaced."""
    result: dict = {}
    for _attempt in range(2):
        before = binding(root, job["paths"])
        if amend(job_dir, job["token"], {"binding": before}) is None:
            return None
        started_at = datetime.now(timezone.utc).isoformat()
        began = time.monotonic()
        observed = run_recorded_falsifier(job["how"], repo_root=root, timeout_s=job["timeout_s"])
        result = {
            "ran": observed.ran,
            "exit_code": observed.exit_code,
            "output": observed.output,
            "started_at": started_at,
            "elapsed_secs": round(time.monotonic() - began, 3),
            **before,
        }
        after = binding(root, job["paths"])
        if after["blobs"] == before["blobs"]:
            return result
    return {**result, **after, **_indeterminate(_CHANGED_WHILE_RUNNING)}


def _run_then(root: Path, job: dict) -> None:
    then = job.get("then")
    if not then:
        return
    step = getattr(importlib.import_module(then["module"]), then["function"])
    args = then.get("args")
    if args is None:
        args = [then["run_id"]] if then.get("run_id") else []
    step(root, *args, job)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Entry for ``spawn_detached``: ``falsifier_job.py <job_dir> --root DIR --token T``."""
    parser = argparse.ArgumentParser(description="detached falsifier job")
    parser.add_argument("job_dir")
    parser.add_argument("--root", required=True)
    parser.add_argument("--token", required=True)
    args = parser.parse_args(argv)
    root, job_dir = Path(args.root), Path(args.job_dir)

    pid = os.getpid()
    job = amend(job_dir, args.token, {"pid": pid, "birth": engine_children.process_birth(pid)})
    if job is not None and job.get("died_twice") and "settled" not in job:
        return _finish(root, job_dir, args.token, job)
    if job is None or job.get("state") != "running":
        return 0

    # The command sees the caller's PYTHONPATH, not the one the detached spawn prepended.
    injected = os.environ.get("PYTHONPATH")
    _set_env("PYTHONPATH", job.get("pythonpath"))
    try:
        try:
            run_id = (job.get("then") or {}).get("run_id")
            if run_id:
                _await_close_job(root, run_id)
            result = _judge(root, job_dir, job)
        except Exception as exc:  # noqa: BLE001 -- the job always ends with a stored result
            result = _indeterminate(f"the falsifier job failed: {type(exc).__name__}: {exc}")
    finally:
        _set_env("PYTHONPATH", injected)
    if result is None:
        return 0
    done = amend(job_dir, args.token, {**result, "state": "done"})
    return 0 if done is None else _finish(root, job_dir, args.token, done)


def _finish(root: Path, job_dir: Path, token: str, done: dict) -> int:
    try:
        _run_then(root, {**done, "job_dir": str(job_dir)})
    except Exception as exc:  # noqa: BLE001 -- recorded, never changes the result
        amend(job_dir, token, {"then_error": f"{type(exc).__name__}: {exc}"})
        print(f"falsifier job then step: {type(exc).__name__}: {exc}", file=sys.stderr)
    return 0


def _set_env(name: str, value: Optional[str]) -> None:
    if value is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = value


if __name__ == "__main__":
    sys.exit(main())
