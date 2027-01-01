"""Resolve a repo's declared JS/TS test runner, run it on spec targets, and parse vitest/jest summaries.

The declaration is the target repo's own: `fast_test_cmd` in `coordinator.local.md` frontmatter, else the
`package.json` test script `detect_test_cmd.detect_node` names. Nothing here writes either file.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import signal
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

from coordinator_core.bash_guards._heavy_command_class import admit_before_spawn, register_spawn, release_spawn
from coordinator_core.install import detect_test_cmd
from coordinator_core.win_portability import LaunchableRefusal, no_console_creationflags, resolve_launchable

#: `zero_run_cause` value a leg stamps when a JS/TS target met no declared runner.
ZERO_RUN_UNDECLARED = "test-runner-undeclared"

#: Message naming the declaration a repo must add; carried verbatim into the leg record and the halt.
MISSING_DECLARATION = (
    "no JS/TS test runner declared: set fast_test_cmd in coordinator.local.md or scripts.test in package.json"
)

#: `run`'s rc when admission refused the launch (EX_TEMPFAIL): a non-zero rc, so the leg reads red and names the reason.
_NOT_ADMITTED_RC = 75

#: Peak GiB `run` reserves for one JS test runner process tree.
_ADMISSION_PEAK_GIB = 1.5

_JS_SOURCE_RE = re.compile(r"\.[jt]sx?$")
_PACKAGE_MANAGERS = ("npm", "pnpm", "yarn")
_VITEST_SUBCOMMANDS = ("run", "watch", "dev", "bench", "related", "list", "init")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_VITEST_TESTS_RE = re.compile(r"^\s*Tests\s+(.*)$", re.MULTILINE)
_VITEST_FILES_RE = re.compile(r"^\s*Test Files\s+(.*)$", re.MULTILINE)
_VITEST_FAIL_RE = re.compile(r"^\s*FAIL\s+(\S.*?)\s*$", re.MULTILINE)
# external-constraint: vitest names a file that did not load `<file> [ <file> ]`.
_VITEST_UNLOADED_RE = re.compile(r"^(?:.* )?(\S.*) \[ \1 \]$")
_JEST_TESTS_RE = re.compile(r"^\s*Tests:\s+(.*)$", re.MULTILINE)
_JEST_SUITES_RE = re.compile(r"^\s*Test Suites:\s+(.*)$", re.MULTILINE)
_JEST_FILE_RE = re.compile(r"^\s*FAIL\s+(\S.*?)\s*$")
_JEST_BULLET_RE = re.compile(r"^\s*●\s+(.+?)\s*$")
_COUNT_RE = {w: re.compile(rf"(\d+)\s+{w}\b") for w in ("passed", "failed")}


_RUNNER_ID_RE = re.compile(r"^(?:\|[^|]*\| )?(\S.*?\.[cm]?[jt]sx?)(?: > (.*))?$")


def repo_node_id(runner_id: str, prefix: str = "") -> str:
    """`<prefix><file>::<title>` for a vitest/jest `<file> > <title>` id, `<prefix><file>` for a bare file; an id
    naming no JS/TS file is returned as it is."""
    found = _RUNNER_ID_RE.match(runner_id)
    if not found or "::" in found[1]:
        return runner_id
    return f"{prefix}{found[1]}" + (f"::{found[2]}" if found[2] else "")


def runner_id_of(node_id: str) -> str:
    """The `<file> > <title>` id records carried for `<file>::<title>` before `repo_node_id`; any other id as it is."""
    file, sep, title = node_id.partition("::")
    return f"{file} > {title}" if sep and is_js_target(file) else node_id


def node_file(target: str) -> str:
    """The file a target names: `target` less a `::<title>` or ` > <title>` part."""
    return str(target).split("::", 1)[0].split(" > ", 1)[0]


def is_js_target(path: str) -> bool:
    """True when `path` names a JS/TS source or spec file (`.js .jsx .ts .tsx`)."""
    return bool(_JS_SOURCE_RE.search(str(path)))


def _frontmatter_value(file: Path, key: str) -> Optional[str]:
    """Value of flat top-level frontmatter `key` in `file`, quotes stripped; None when absent or empty."""
    if not detect_test_cmd.key_present(file, key):
        return None
    lines = file.read_text(encoding="utf-8", errors="replace").splitlines()
    dashes = [i for i, ln in enumerate(lines) if ln == "---"]
    prefix = f"{key}:"
    for i in range(dashes[0] + 1, dashes[1]):
        if lines[i].startswith(prefix):
            return lines[i][len(prefix):].strip().strip('"').strip("'") or None
    return None


def _tool_of(token: str) -> str:
    return re.sub(r"\.(?:cmd|exe|js|mjs|cjs)$", "", os.path.basename(token.replace("\\", "/")))


def _is_pytest_shaped(argv: List[str]) -> bool:
    return any(_tool_of(t) in ("pytest", "py.test") for t in argv)


def _package_scripts(root: Path) -> Dict[str, str]:
    try:
        data = json.loads((root / "package.json").read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return {}
    scripts = data.get("scripts") if isinstance(data, dict) else None
    return {k: v for k, v in scripts.items() if isinstance(v, str)} if isinstance(scripts, dict) else {}


def _script_name(argv: List[str]) -> Optional[str]:
    """The package script a `npm|pnpm|yarn` invocation names, or None when argv is not that shape."""
    if _tool_of(argv[0]) not in _PACKAGE_MANAGERS or len(argv) < 2:
        return None
    if argv[1] in ("run", "run-script"):
        return argv[2] if len(argv) > 2 and not argv[2].startswith("-") else None
    if argv[1].startswith("-") or _tool_of(argv[1]) in ("vitest", "jest", "exec", "dlx", "x"):
        return None
    return argv[1]


def _kind_of(argv: List[str], root: Path) -> str:
    for token in argv:
        tool = _tool_of(token)
        if tool in ("vitest", "jest"):
            return tool
    name = _script_name(argv)
    if name is not None:
        body = _package_scripts(root).get(name, "")
        match = re.search(r"\b(vitest|jest)\b", body)
        if match:
            return match.group(1)
    return "other"


def _force_non_interactive(argv: List[str], kind: str) -> List[str]:
    out = list(argv)
    script_shape = _script_name(out) is not None
    if kind == "jest" and "--ci" not in out:
        if script_shape:
            out += ["--"] if "--" not in out else []
            out.append("--ci")
        else:
            out.append("--ci")
    elif kind == "vitest" and not script_shape:
        idx = next(i for i, t in enumerate(out) if _tool_of(t) == "vitest")
        nxt = out[idx + 1] if idx + 1 < len(out) else ""
        if "--run" not in out and nxt not in _VITEST_SUBCOMMANDS:
            out.insert(idx + 1, "run")
    return out


def _candidate(cmd: str, root: Path, declared_by: str) -> Optional[Dict[str, Any]]:
    try:
        argv = shlex.split(cmd)
    except ValueError:
        return None
    if not argv or _is_pytest_shaped(argv):
        return None
    kind = _kind_of(argv, root)
    return {"argv": _force_non_interactive(argv, kind), "kind": kind, "declared_by": declared_by}


def resolve_declared_runner(root: Path) -> Dict[str, Any]:
    """The JS/TS runner `root` declares: `{argv, kind, declared_by}`, or `{undeclared: MISSING_DECLARATION}`.

    Order: `fast_test_cmd` in `coordinator.local.md` (a pytest-shaped value is not a JS runner and falls
    through), then the test script `detect_node` names in `package.json`. `kind` is vitest, jest or other;
    argv is made non-interactive (vitest `run`, jest `--ci`).
    """
    root = Path(root)
    declared = _frontmatter_value(root / "coordinator.local.md", "fast_test_cmd")
    if declared:
        found = _candidate(declared, root, "coordinator.local.md:fast_test_cmd")
        if found:
            return found
    detection = detect_test_cmd.detect_node(root)
    if detection and detection.fast:
        argv = shlex.split(detection.fast)
        name = _script_name(argv)
        if name is not None and "test" in name:
            found = _candidate(detection.fast, root, f"package.json:scripts.{name}")
            if found:
                return found
    return {"undeclared": MISSING_DECLARATION}


_VITEST_CONFIG_NAMES = tuple(f"vitest.config.{ext}" for ext in ("ts", "mts", "cts", "js", "mjs", "cjs"))
_LOAD_FAILURE_RE = re.compile(
    r"ERR_UNSUPPORTED_TYPESCRIPT_SYNTAX|ERR_MODULE_NOT_FOUND|ERR_REQUIRE_ESM|failed to load|SyntaxError|Cannot find (?:module|package)",
)


def _package_declares_vitest(pkg_dir: Path) -> Optional[str]:
    """What in `pkg_dir` declares vitest (`vitest.config.*`, a dependency, or a `scripts.test` entry), else None."""
    for name in _VITEST_CONFIG_NAMES:
        if (pkg_dir / name).is_file():
            return name
    try:
        data = json.loads((pkg_dir / "package.json").read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    for key in ("devDependencies", "dependencies"):
        if isinstance(data.get(key), dict) and "vitest" in data[key]:
            return f"package.json:{key}.vitest"
    test_script = data.get("scripts", {}).get("test") if isinstance(data.get("scripts"), dict) else None
    if isinstance(test_script, str) and re.search(r"\bvitest\b", test_script):
        return "package.json:scripts.test"
    return None


def _vitest_argv(pkg_dir: Path, repo_root: Path) -> List[str]:
    """`vitest run` through the package manager whose lockfile the package (or the repo root) carries."""
    for base in (pkg_dir, repo_root):
        if (base / "pnpm-lock.yaml").is_file():
            return ["pnpm", "exec", "vitest", "run"]
        if (base / "yarn.lock").is_file():
            return ["yarn", "exec", "vitest", "run"]
    return ["npx", "vitest", "run"]


def resolve_target_runner(target: str, repo_root: Path) -> Dict[str, Any]:
    """The package root and declared runner that own `target`: `{package_root, rel_target, runner}`.

    Walks from the target's directory up to `repo_root` with stat and read only (no spawn); the nearest
    directory holding a `package.json` or a `vitest.config.*` is the package root. `runner` is
    `{argv, kind: "vitest", declared_by}` when that package declares vitest, run from `package_root` with
    `rel_target`; None when it declares none (the caller falls back to `resolve_declared_runner`).
    `package_root` is None when the walk met no package; `target` outside `repo_root` is treated that way.
    """
    root = Path(repo_root).resolve()
    path = Path(target)
    abs_target = (path if path.is_absolute() else root / path).resolve()
    out: Dict[str, Any] = {"package_root": None, "rel_target": str(target), "runner": None}
    try:
        abs_target.relative_to(root)
    except ValueError:
        return out
    current = abs_target.parent
    while True:
        if (current / "package.json").is_file() or any((current / n).is_file() for n in _VITEST_CONFIG_NAMES):
            declared_by = _package_declares_vitest(current)
            out["package_root"] = current
            out["rel_target"] = abs_target.relative_to(current).as_posix()
            if declared_by:
                out["runner"] = {"argv": _vitest_argv(current, root), "kind": "vitest", "declared_by": declared_by}
            return out
        if current == root or current.parent == current:
            return out
        current = current.parent


def load_failure_infra_message(kind: str, argv: List[str], rc: int, passed: int, failed: int, output: str) -> Optional[str]:
    """`test_infra_failure: ...` naming the runner and the load error when a run exited non-zero having run
    no test and its output shows a load failure; None otherwise (a real red, or a clean run)."""
    if rc == 0 or passed or failed:
        return None
    text = _ANSI_RE.sub("", output or "")
    for line in text.splitlines():
        if _LOAD_FAILURE_RE.search(line):
            runner = " ".join(argv) if argv else kind
            return f"test_infra_failure: {kind} runner ({runner}) could not load the target, zero tests ran: {line.strip()[:300]}"
    return None


def _pnpm_exec_form(argv: List[str], cwd: Any) -> Optional[List[str]]:
    """`pnpm exec <script body>` for a pnpm script that is a bare vitest/jest command, else None.

    external-constraint: pnpm 11 drops arguments after a script name, so targets would never reach the runner.
    """
    name = _script_name(argv)
    if name is None or _tool_of(argv[0]) != "pnpm":
        return None
    body = _package_scripts(Path(cwd)).get(name, "")
    try:
        tokens = shlex.split(body)
    except ValueError:
        return None
    if not tokens or _tool_of(tokens[0]) not in ("vitest", "jest") or any(t in ("&&", "||", ";", "|") for t in tokens):
        return None
    kind = _tool_of(tokens[0])
    extras = [t for t in argv[argv.index(name) + 1:] if t != "--"]
    return _force_non_interactive(["pnpm", "exec"] + tokens + extras, kind)


def _opaque_script_vitest_form(argv: List[str], targets: List[str], cwd: Any) -> Optional[List[str]]:
    """`<pm> exec vitest run` for a package script whose body names no runner (a wrapper that ignores file
    arguments) in a repo that depends on vitest, else None. Playwright specs under an `e2e` directory opt out."""
    name = _script_name(argv)
    if name is None or not targets:
        return None
    root = Path(cwd)
    body = _package_scripts(root).get(name)
    if body is None or re.search(r"\b(vitest|jest|playwright)\b", body):
        return None
    if any("e2e" in re.split(r"[\\/]", t) for t in targets):
        return None
    try:
        data = json.loads((root / "package.json").read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None
    if not any(isinstance(data.get(k), dict) and "vitest" in data[k] for k in ("dependencies", "devDependencies")):
        return None
    manager = _tool_of(argv[0])
    prefix = {"npm": ["npm", "exec", "--"], "pnpm": ["pnpm", "exec"], "yarn": ["yarn", "exec"]}[manager]
    return [*prefix, "vitest", "run"]


def run(argv: List[str], targets: List[str], cwd: Any, budget_s: float) -> Dict[str, Any]:
    """Run the declared `argv` on `targets` in `cwd` within `budget_s`; returns `{rc, stdout, stderr, argv}`.

    `argv` in the result is the full spawned command, targets included. A package-script invocation gets the
    targets after `--`. `argv[0]` is resolved with `resolve_launchable` (Windows `.cmd`/`.exe`, never `.ps1`); a missing binary or a
    `.ps1`-only refusal (its text in `stderr`, nothing spawned) is rc 127 and a timeout is rc 124 (the whole process group is killed on posix).
    """
    scoped = _opaque_script_vitest_form(argv, targets, cwd)
    full = scoped or _pnpm_exec_form(argv, cwd) or list(argv)
    if targets:
        if _script_name(full) is not None and "--" not in full:
            full.append("--")
        full += list(targets)
    try:
        full[0] = resolve_launchable(full[0]) or full[0]
    except LaunchableRefusal as exc:
        return {"rc": 127, "stdout": "", "stderr": str(exc), "argv": full}
    env = {k: v for k, v in os.environ.items() if k != "FORCE_COLOR"}
    env.update({"CI": "1", "NO_COLOR": "1"})
    group = {"start_new_session": True} if os.name == "posix" else {}
    admission = admit_before_spawn("js-test-runner", _ADMISSION_PEAK_GIB)
    if not admission.admitted:
        return {"rc": _NOT_ADMITTED_RC, "stdout": "", "stderr": f"js runner not admitted: {admission.reason}", "argv": full}
    try:
        proc = subprocess.Popen(
            full, cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
            errors="replace", env=env, **group, **no_console_creationflags(),
        )
    except FileNotFoundError as exc:
        return {"rc": 127, "stdout": "", "stderr": str(exc), "argv": full}
    try:
        register_spawn(admission.key, admission.peak_gib, proc.pid)
        try:
            stdout, stderr = proc.communicate(timeout=budget_s)
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            try:
                out, _ = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                out = ""
            return {"rc": 124, "stdout": out or "", "stderr": f"timed out after {budget_s}s", "argv": full}
        return {"rc": proc.returncode, "stdout": stdout, "stderr": stderr, "argv": full}
    finally:
        release_spawn(admission.key, proc.pid)


def _kill_tree(proc: "subprocess.Popen[str]") -> None:
    """Kill `proc` and, on posix, its whole process group so node grandchildren release the pipes."""
    if os.name == "posix":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError):
            pass
    proc.kill()


def _count(line: str, word: str) -> int:
    match = _COUNT_RE[word].search(line)
    return int(match.group(1)) if match else 0


def _dedupe(ids: List[str]) -> List[str]:
    return list(dict.fromkeys(ids))


def _parse_vitest(text: str) -> Dict[str, Any]:
    tests = _VITEST_TESTS_RE.search(text)
    files = _VITEST_FILES_RE.search(text)
    failing = _dedupe([_VITEST_UNLOADED_RE.sub(r"\1", name) for name in _VITEST_FAIL_RE.findall(text)])
    if tests:
        passed, failed = _count(tests.group(1), "passed"), _count(tests.group(1), "failed")
    elif files and _count(files.group(1), "failed"):
        passed, failed = 0, _count(files.group(1), "failed")
    else:
        return {"passed": 0, "failed": 0, "failing": failing, "parsed": False}
    return {"passed": passed, "failed": failed, "failing": failing, "parsed": True}


def _parse_jest(text: str) -> Dict[str, Any]:
    failing: List[str] = []
    current = ""
    for line in text.splitlines():
        file_match = _JEST_FILE_RE.match(line)
        if file_match:
            current = file_match.group(1)
            continue
        bullet = _JEST_BULLET_RE.match(line)
        if bullet and current:
            name = bullet.group(1)
            if name.startswith("Console") or name.startswith("Test suite failed to run"):
                if name.startswith("Test suite failed"):
                    failing.append(current)
                continue
            failing.append(" > ".join([current] + [p.strip() for p in name.split("›")]))
    failing = _dedupe(failing)
    tests = _JEST_TESTS_RE.search(text)
    suites = _JEST_SUITES_RE.search(text)
    if tests:
        passed, failed = _count(tests.group(1), "passed"), _count(tests.group(1), "failed")
        if not failed and suites and _count(suites.group(1), "failed"):
            failed = _count(suites.group(1), "failed")
    elif suites and _count(suites.group(1), "failed"):
        passed, failed = 0, _count(suites.group(1), "failed")
    else:
        return {"passed": 0, "failed": 0, "failing": failing, "parsed": False}
    return {"passed": passed, "failed": failed, "failing": failing, "parsed": True}


def parse_summary(kind: str, text: str) -> Dict[str, Any]:
    """Counts from one vitest/jest run's output: `{passed, failed, failing: [ids], parsed}`.

    vitest ids read `file > suite > test`; jest ids are the `●` header prefixed with its file in the same
    shape. Any other `kind`, or output with no summary line, is `parsed: False` with zero counts.
    """
    clean = _ANSI_RE.sub("", text or "")
    if kind == "vitest":
        return _parse_vitest(clean)
    if kind == "jest":
        return _parse_jest(clean)
    return {"passed": 0, "failed": 0, "failing": [], "parsed": False}
