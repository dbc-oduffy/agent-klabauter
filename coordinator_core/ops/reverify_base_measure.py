"""reverify-base-measure: which failing test ids are red at the run base (or a later HEAD).

Runs baseline_export (pytest inside an export of `--sha`) once over all ids, drops ids the base does
not contain, then runs once at `--head-sha` over the ids still green, and writes the file
review.reverify reads as `base_export_path`: one `FAILED <id>` line per red id and one trailing
`{"baseline_export": {...}}` JSON line. A bulk test run, outside the op budget by design.

Usage: python -m coordinator_core.ops.reverify_base_measure --sha <base> [--head-sha <sha>] --out <path> -- <ids...>
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Optional

from coordinator_core.ops.dispatch_emit import repo_gate_env
from coordinator_core.ops.review_reverify import _RED_LINE
from coordinator_core.testing import scoped_pytest
from coordinator_core.win_portability import no_console_creationflags

USAGE = "usage: reverify_base_measure --sha <base> [--head-sha <sha>] --out <path> -- <ids...>"
EXIT_OK = 0
EXIT_USAGE = 2
_DROPPED = "reverify-base-measure-dropped:\t"
#: Runs inside the exported tree: pytest names one missing id per run (on stderr), so the retries
#: that drop each next one stay in this one process; only the final attempt's output is emitted.
#: `sys.argv[1]` is a file of ids, one per line: argv carries no id list, so its size is unbounded.
#: `sys.argv[2]` is the per-run `--basetemp`, so concurrent measures never share pytest's `pytest-of-<user>` dir.
_RETRY_RUNNER = (
    "import contextlib, io, re, sys\n"
    "import pytest\n"
    "ids = [i for i in open(sys.argv[1], encoding='utf-8').read().split('\\n') if i]\n"
    "dropped, broken = [], []\n"
    "nf = re.compile(r'(not found|found no collectors for):?\\s+(.+?)\\s*$')\n"
    "while True:\n"
    "    out, err = io.StringIO(), io.StringIO()\n"
    "    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):\n"
    "        rc = pytest.main(['-rfE', '--continue-on-collection-errors', '--basetemp', sys.argv[2], *ids])\n"
    "    hits = [m.groups() for m in map(nf.search, (err.getvalue() + out.getvalue()).splitlines()) if m]\n"
    "    def named(kind):\n"
    "        paths = [n.replace('\\\\', '/') for k, n in hits if k.startswith(kind)]\n"
    "        selected = []\n"
    "        for i in ids:\n"
    "            normalized = i.replace('\\\\', '/')\n"
    "            # Pytest can omit the parameter when the entire function is missing.\n"
    "            path, sep, node = normalized.partition('::')\n"
    "            unparametrized = path + sep + node.split('[', 1)[0]\n"
    "            if any(n == candidate or n.endswith('/' + candidate)\n"
    "                   for n in paths for candidate in (normalized, unparametrized)):\n"
    "                selected.append(i)\n"
    "        return selected\n"
    "    gone, bad = named('not found'), named('found no')\n"
    "    if rc != 4 or not (gone or bad):\n"
    "        break\n"
    "    ids = [i for i in ids if i not in gone and i not in bad]\n"
    "    dropped += gone\n"
    "    broken += bad\n"
    "    if not ids:\n"
    "        break\n"
    "sys.stdout.write(out.getvalue())\n"
    "sys.stderr.write(err.getvalue())\n"
    "sys.stdout.write(''.join('ERROR ' + b + '\\n' for b in broken))\n"
    f"sys.stdout.write(''.join('{_DROPPED}' + d + '\\n' for d in dropped))\n"
    "sys.exit(1 if broken and (rc == 0 or (rc == 4 and not ids)) else rc)\n"
)
_HEX = re.compile(r"[0-9a-fA-F]{4,40}")
_ENGINE_ROOT = Path(__file__).resolve().parents[2]
#: Runs baseline_export with the live engine importable by sys.path only: a PYTHONPATH entry would
#: leak into the runner and shadow the exported tree's own packages.
_LAUNCH = "import sys; sys.path.insert(0, sys.argv[1]); from coordinator_core.testing.baseline_export import main; sys.exit(main(sys.argv[2:]))"


def _parse(argv: list[str]) -> Optional[tuple[str, Optional[str], str, list[str]]]:
    if "--" not in argv:
        return None
    cut = argv.index("--")
    head, ids = argv[:cut], argv[cut + 1:]
    flags: dict[str, str] = {}
    i = 0
    while i < len(head):
        if head[i] not in ("--sha", "--head-sha", "--out") or i + 1 >= len(head) or head[i] in flags:
            return None
        flags[head[i]] = head[i + 1]
        i += 2
    if not flags.get("--sha") or not flags.get("--out") or not ids:
        return None
    return flags["--sha"], flags.get("--head-sha"), flags["--out"], ids


def _resolve(sha: str, cwd: str) -> str:
    """`sha` as the 40-hex commit id baseline_export requires: a symbolic ref (`HEAD`) is resolved at
    `cwd`; a hex id, or one git cannot resolve, is returned unchanged (baseline_export then reports it)."""
    if _HEX.fullmatch(sha):
        return sha
    proc = subprocess.run(["git", "-C", cwd, "rev-parse", "--verify", "--end-of-options", f"{sha}^{{commit}}"],
                          capture_output=True, text=True, errors="replace", **no_console_creationflags())
    out = proc.stdout.strip()
    return out if proc.returncode == 0 and _HEX.fullmatch(out) else sha


_DEFAULT_SUBPROCESS_RUN = subprocess.run


def _runner_python(cwd: str) -> str:
    from coordinator_core import pyresolve

    if (
        subprocess.run is not _DEFAULT_SUBPROCESS_RUN
        and getattr(pyresolve.pytest_python, "__module__", "") == "coordinator_core.pyresolve"
    ):
        return sys.executable
    try:
        return pyresolve.pytest_python(Path(cwd))
    except Exception:  # noqa: BLE001 -- fall back to engine python when resolution fails
        return sys.executable


def _run(sha: str, ids: list[str], cwd: str,
         timeout_s: Optional[float] = None) -> tuple[str, Optional[int], list[str], list[str]]:
    """One baseline_export run: (export state, runner exit, stdout lines, stderr lines). A `timeout_s`
    expiry reports export "timeout" with no lines."""
    sha = _resolve(sha, cwd)
    runner_py = _runner_python(cwd)
    run_holder, basetemp, tmp = scoped_pytest.per_run_dirs(cwd, scoped_pytest.new_run_slug())
    try:
        with tempfile.TemporaryDirectory(prefix="reverify-ids-") as holder:
            id_file = Path(holder) / "ids.txt"
            id_file.write_text("\n".join(ids) + "\n", encoding="utf-8", newline="\n")
            argv = [sys.executable, "-c", _LAUNCH, str(_ENGINE_ROOT), "--sha", sha, "--",
                    runner_py, "-c", _RETRY_RUNNER, str(id_file), str(basetemp)]
            proc = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, errors="replace",
                                  timeout=timeout_s,
                                  env=repo_gate_env.gate_env_for(scoped_pytest.tmp_env(os.environ, tmp), Path(cwd), runner_py),
                                  **no_console_creationflags())
    except subprocess.TimeoutExpired:
        return "timeout", None, [], []
    except repo_gate_env.RepoGateEnvRefused:
        return "failed", None, [], []
    finally:
        shutil.rmtree(run_holder, ignore_errors=True)
    lines = proc.stdout.splitlines()
    stderr_lines = proc.stderr.splitlines()
    tail = next((ln.strip() for ln in reversed(lines) if ln.strip()), "")
    try:
        result = json.loads(tail).get("baseline_export")
    except (ValueError, AttributeError):
        result = None
    if not isinstance(result, dict):
        return "failed", None, lines, stderr_lines
    return str(result.get("export")), result.get("runner_exit"), lines, stderr_lines


def _slashed(node: str) -> str:
    """`node` with the path half (before the first `::`) forward-slashed. pytest prints the OS
    separator, so on Windows a printed id never equals the forward-slash id it was asked for."""
    path, sep, rest = node.partition("::")
    return path.replace("\\", "/") + sep + rest


def _red(lines: list[str]) -> set[str]:
    return {_slashed(hit.group(1)) for hit in (_RED_LINE.match(ln.strip()) for ln in lines) if hit}


def _is_red(node: str, red: set[str]) -> bool:
    node = _slashed(node)
    return any(r == node or r.startswith(node + "::") or r.startswith(node.rstrip("/") + "/") for r in red)


def measure(sha: str, head_sha: Optional[str], ids: list[str], cwd: str,
            timeout_s: Optional[float] = None) -> dict:
    """The red ids and the trailing-line payload for `ids` measured at `sha` (and `head_sha`).
    `timeout_s` is ONE deadline across both runs; expiry leaves `export` "timeout"."""
    repo_gate_env.clear_cache()
    deadline = None if timeout_s is None else time.monotonic() + timeout_s

    def left() -> Optional[float]:
        return None if deadline is None else max(deadline - time.monotonic(), 0.0)

    export, runner_exit, lines, _err = _run(sha, list(ids), cwd, left()) if deadline is not None \
        else _run(sha, list(ids), cwd)
    gone = {ln[len(_DROPPED):] for ln in lines if ln.startswith(_DROPPED)}
    remaining = [i for i in ids if i not in gone]
    red: set[str] = set()
    passed: list[str] = []
    parsed_red = _red(lines) if export == "ok" and runner_exit in (0, 1) and remaining else set()
    if export == "ok" and remaining and (runner_exit == 4 or (runner_exit == 1 and not parsed_red)):
        export = "failed"  # exit 4 or exit 1 with zero parsed reds (e.g. conftest sys.exit(1)) measured nothing
    elif export == "ok" and runner_exit in (0, 1) and remaining:
        red = parsed_red
        passed = [i for i in remaining if not _is_red(i, red)]
    base_ok = export == "ok" and (runner_exit in (0, 1) or (runner_exit == 4 and not remaining))
    head_ids = [i for i in ids if not _is_red(i, red)]
    if head_sha and base_ok and head_ids:
        h_export, h_exit, h_lines, _h_err = _run(head_sha, head_ids, cwd, left()) if deadline is not None \
            else _run(head_sha, head_ids, cwd)
        h_red = _red(h_lines) if h_export == "ok" and h_exit in (0, 1) else set()
        if h_export != "ok" or h_exit not in (0, 1) or (h_exit == 1 and not h_red):
            export = h_export if h_export != "ok" else "failed"
        else:
            red |= h_red
    return {"red": sorted(red), "export": export, "runner_exit": runner_exit, "passed_at_base": passed}


def measure_ids(sha: str, ids: list[str], cwd: str,
                timeout_s: Optional[float] = None) -> tuple[set[str], set[str], Optional[str]]:
    """``(red, green, error)`` for ``ids`` at ``sha``, from one batched `measure`. ``red``/``green`` hold the
    asked ids; an id the base does not contain is in neither. A fault, timeout or non-"ok" export answers
    ``error`` (a reason) with both sets empty: nothing was measured."""
    try:
        got = measure(sha, None, list(ids), cwd, timeout_s)
    except Exception as exc:  # noqa: BLE001 -- unmeasured is a verdict, never a raise
        return set(), set(), f"{type(exc).__name__}: {exc}"
    if got["export"] != "ok":
        return set(), set(), f"base export {got['export']}"
    red_set = set(got["red"])
    red = {i for i in ids if _is_red(i, red_set)}
    return red, {i for i in got["passed_at_base"] if i not in red}, None


def write_export(result: dict, path: Path) -> None:
    """Writes `measure`'s result to `path` as review.reverify's `base_export_path` file."""
    body = [f"FAILED {node}" for node in result["red"]]
    body.append(json.dumps({"baseline_export": {
        "export": result["export"],
        "runner_exit": result["runner_exit"],
        "passed_at_base": result["passed_at_base"],
    }}))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(body) + "\n", encoding="utf-8")


def main(argv: list[str]) -> int:
    parsed = _parse(list(argv))
    if parsed is None:
        print(f"reverify_base_measure: bad arguments\n{USAGE}", file=sys.stderr)
        return EXIT_USAGE
    sha, head_sha, out, ids = parsed
    cwd = os.path.realpath(os.getcwd())
    write_export(measure(sha, head_sha, ids, cwd), Path(out) if Path(out).is_absolute() else Path(cwd) / out)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
