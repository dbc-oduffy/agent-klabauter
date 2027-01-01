"""Live check: ``dispatch.commit_merge`` folds large-file distant hunks like ``git merge-file`` and names real overlaps.

Builds scratch repos under ``tempfile.mkdtemp``, runs this checkout's ``python -m coordinator_core.invoke`` against
each (cold), and compares the folded worktree bytes and the refusal record's ``detail.hunks`` with ``git merge-file``
output. Prints one ``fold-10k-apart``, one ``printed-refusal`` and one ``overlap`` line; exits 0 only when all hold.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

CHECKOUT = Path(__file__).resolve().parents[3]
LINES = 12000
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
BIG = "big.txt"


def _run(args: list, cwd: Path, *, env=None, input: bytes | None = None, ok=(0,)) -> subprocess.CompletedProcess:
    res = subprocess.run(args, cwd=str(cwd), env=env, input=input, capture_output=True, creationflags=NO_WINDOW)
    if res.returncode not in ok:
        raise RuntimeError(f"{args!r} exited {res.returncode}: {res.stderr.decode('utf-8', 'replace')}")
    return res


def _git(args: list, cwd: Path, **kw) -> str:
    return _run(["git", *args], cwd, **kw).stdout.decode("utf-8", "replace")


def _text(edits: dict) -> str:
    return "".join(f"{edits.get(i, f'row{i}')}\n" for i in range(1, LINES + 1))


def _write(root: Path, name: str, text: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _build(root: Path, ours: dict, theirs: dict) -> dict:
    """A repo whose HEAD is ``main``, ``theirs`` changes ``big.txt`` by ``theirs`` edits, the worktree ``big.txt`` carries ``ours``."""
    root.mkdir(parents=True)
    _git(["init", "-q", "-b", "main"], root)
    for key, value in (("user.email", "t@example.com"), ("user.name", "t"), ("core.autocrlf", "false")):
        _git(["config", key, value], root)
    _write(root, BIG, _text({}))
    _write(root, "c.txt", "base\n")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "base"], root)
    _git(["checkout", "-q", "-b", "theirs"], root)
    _write(root, BIG, _text(theirs))
    _write(root, "c.txt", "theirs\n")
    _git(["add", "-A"], root)
    _git(["commit", "-q", "-m", "theirs"], root)
    _git(["checkout", "-q", "main"], root)
    _write(root, "c.txt", "ours\n")
    _git(["add", "-A"], root)
    _git(["commit", "-q", "-m", "ours"], root)
    _write(root, "resolved/c.txt", "resolved\n")
    _write(root, BIG, _text(ours))
    return {
        "theirs_ref": "theirs", "resolved_dir": "resolved", "conflicted": ["c.txt"],
        "message": "Merge theirs into main", "expected_head": _git(["rev-parse", "HEAD"], root).strip(),
    }


def _env() -> dict:
    env = {**os.environ, "COORDINATOR_ENGINE_ROOT": str(CHECKOUT), "COORDINATOR_DOOR_ENGINE_ROOT": str(CHECKOUT),
           "COORDINATOR_WARM": "0",
           "PYTHONPATH": os.pathsep.join(filter(None, [str(CHECKOUT), os.environ.get("PYTHONPATH")]))}
    for key in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS"):
        env.setdefault(key, "4")
    return env


def _invoke(op: str, params: dict, repo: Path) -> dict:
    """The CLI's stdout as a dict: the op's result, or the printed brief when it refused."""
    res = _run([sys.executable, "-m", "coordinator_core.invoke", op, "--allow-unstamped-dispatch",
                "--repo", str(repo), "--params-file", "-"],
               repo, env=_env(), input=json.dumps(params).encode("utf-8"), ok=(0, 1))
    try:
        body = json.loads(res.stdout.decode("utf-8"))
    except ValueError:
        raise RuntimeError(f"{op} exited {res.returncode} without a JSON reply: "
                           f"{res.stderr.decode('utf-8', 'replace')}") from None
    if "error" in body and "refused" not in body:
        raise RuntimeError(f"{op} errored: {body['error']}")
    return body.get("result", body)


def _full_reply(printed: dict, repo: Path) -> dict:
    """The unprojected result the CLI wrote to the printed brief's record file."""
    body = json.loads((repo / printed["record"]).read_text(encoding="utf-8"))
    return body.get("result", body)


def _merge_file(scratch: Path, ours: dict, theirs: dict, *, diff3: bool = False):
    """``(exit code, merged bytes)`` of ``git merge-file -p`` over base/ours/theirs images."""
    for name, edits in (("ours", ours), ("base", {}), ("theirs", theirs)):
        _write(scratch, name, _text(edits))
    args = ["merge-file", "-p", *(["--diff3"] if diff3 else []), "ours", "base", "theirs"]
    res = _run(["git", *args], scratch, ok=range(0, 128))
    return res.returncode, res.stdout


def _conflict_base_range(merged: bytes) -> str:
    """The base line range of the one conflict in single-line-substitution ``--diff3`` output."""
    lines = merged.decode("utf-8").split("\n")
    start = next(i for i, ln in enumerate(lines) if ln.startswith("<<<<<<< "))
    mid = next(i for i, ln in enumerate(lines) if ln.startswith("||||||| "))
    end = next(i for i, ln in enumerate(lines) if ln.startswith("=======") and i > mid)
    first = start + 1
    return f"{first}-{first + (end - mid - 1) - 1}"


def _fold(root: Path, ours: dict, theirs: dict, oracle: bytes) -> None:
    params = _build(root, ours, theirs)
    out = _invoke("dispatch.commit_merge", params, root)
    if out.get("ok") is not True or out["synced"]["folded"] != [BIG]:
        raise RuntimeError(f"fold refused or not folded: {out}")
    got = (root / BIG).read_bytes()
    if got != oracle:
        raise RuntimeError("folded worktree bytes differ from git merge-file")


def main() -> int:
    scratch = Path(tempfile.mkdtemp(prefix="own-delta-fold-live-"))
    try:
        for label, ours, theirs in (
            ("dirty@100 theirs@10100", {100: "LOCAL100"}, {10100: "THEIRS10100"}),
            ("dirty@10100 theirs@100", {10100: "LOCAL10100"}, {100: "THEIRS100"}),
        ):
            code, oracle = _merge_file(scratch, ours, theirs)
            if code != 0:
                raise RuntimeError(f"git merge-file conflicts on the {label} fixture")
            _fold(scratch / label.replace("@", "-").replace(" ", "_"), ours, theirs, oracle)
        print("fold-10k-apart: ok both directions == git merge-file")

        ours, theirs = {10100: "LOCAL10100"}, {10100: "THEIRS10100"}
        code, merged = _merge_file(scratch, ours, theirs, diff3=True)
        if code <= 0:
            raise RuntimeError("git merge-file did not conflict on the overlap fixture")
        expected = _conflict_base_range(merged)
        root = scratch / "overlap"
        params = _build(root, ours, theirs)
        before = (root / BIG).read_bytes()
        printed = _invoke("dispatch.commit_merge", params, root)
        fact = str(printed.get("fact"))
        if (printed.get("refused") != "dirty-target" or BIG not in fact or not printed.get("next")
                or "the reply gave no reason" in fact):
            raise RuntimeError(f"printed refusal lacks its reason or next action: {printed}")
        print(f"printed-refusal: {json.dumps(printed)}")
        out = _full_reply(printed, root)
        if out.get("ok") is not False or out.get("refused") != "dirty-target":
            raise RuntimeError(f"overlap was not refused dirty-target: {out}")
        hunks = (out.get("detail") or {}).get("hunks", {}).get(BIG)
        if not hunks or hunks[0].get("base_lines") != expected:
            raise RuntimeError(f"detail.hunks[{BIG}] {hunks} does not name git merge-file's range {expected}")
        if (root / BIG).read_bytes() != before:
            raise RuntimeError("the overlap refusal changed the worktree")
        print(f"overlap: dirty-target hunks={BIG}:{hunks[0]['base_lines']} == git merge-file conflict")
        return 0
    except (RuntimeError, OSError, ValueError, StopIteration) as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
