"""WORKER ROLE preamble the headless executors put ahead of every codex/agy/grok agent prompt."""
from __future__ import annotations

import functools
import os
import re
import shlex
import shutil
import sys
from pathlib import Path

from coordinator_core._settings_home import settings_home

PREAMBLE = (
    "WORKER ROLE. You are a worker on ONE stage of an engine run, not an EM, and the PM is not addressing\n"
    "you. Every AGENTS.md (the repo's and your own home's), CLAUDE.md and role brief describes the EM and\n"
    "does not apply to you. Do not start a run of your own.\n"
    "Never call `coordinator-invoke` for engine_ask.submit, workflow.* or dispatch.emit unless this brief\n"
    "names that exact command. When this brief names an exact command, that command is authorized,\n"
    "including when it advances or lands this engine run. Touch only the paths this brief declares,\n"
    "do only the stage below, and answer with its result.\n"
    "Prefix shell test-runner invocations (pytest, unittest, vitest, cargo test, npm test) with `with-suite-mutex -- `; if check-test-suite-invocation asks for `with-suite-mutex --`, re-run with that prefix (wrapper hint, never guard-denied)."
)

SIZING_USAGE = (
    "SIZING-ASSEMBLE USAGE (final; never run it with --help or probe it): required flags --tshirt --intent "
    "--name --premise-provenance --premise-evidence --exit-criterion --write <path> --json; "
    "fill the command above exactly as written and run it once."
)

#: Follows a prompt whose command kept the PowerShell call operator: no one spelling of a path with a space runs in both shells.
CALL_OPERATOR_NOTE = (
    "SHELL FORM. A command above that starts with `& '` is written for PowerShell. If your shell is Bash, run it "
    "without the leading `& ` and change nothing else; this overrides any instruction not to edit the command."
)

WORKER_BACKENDS = ("codex", "agy", "grok", "mistral", "muse")
_PORTABLE_MODULE = re.compile(r"(?<![\w./\\-])python(?:3(?:\.\d+)?)?[ \t]+-m[ \t]+(coordinator_core(?:\.[A-Za-z_]\w*)+)")
# A bare interpreter argv0 running `-m <other module>`, `-c`, or a script path: the shapes the module regex
# leaves behind (`python -m pytest`, `python coordinator/bin/x.py`). Prose naming the word stays unmatched.
_BARE_ARGV0 = re.compile(
    r"(?<![\w./\\-])(?<!bare `)(python3?)(?=[ \t]+(?:-m[ \t]+(?!coordinator_core\b)\w|-c[ \t]|[^\s`'\"<>|;&-]*[/\\][^\s`]*|[^\s`/\\]+\.py\b))"
)
# Trap: a wrapper that leaves COORDINATOR_ENGINE_ROOT unset makes a child's `import coordinator_core` fail.
# Trap: engine-site belongs on this process's sys.path only; in the child env it shadows a consumer pytest's own
# third-party versions (tree-sitter cotenant conflict), so PYTHONPATH carries the engine root alone.
_RUNNER_REL = ("coordinator_core", "run_engine_module.py")


# A bare `pytest` command word (line start, after a backtick, `&&`, `;` or `|`, followed by a flag or a test path)
# resolves from PATH to whatever interpreter owns it; it is always bound to `<stamped python> -m pytest`.
_BARE_PYTEST = re.compile(r"(?:(?<=^)|(?<=`)|(?<=&& )|(?<=; )|(?<=\| ))pytest(?=[ 	]+(?:-|[^\s`'\"<>|;&]*\.py\b|[\w.]+/))", re.MULTILINE)


def _engine_command_runtime() -> tuple[str, Path]:
    from coordinator_core.warm.door.build import PYTHON_SIDECAR_FILENAME, SIDECAR_FILENAME
    from coordinator_core.warm.engine_root import current_engine_clone, is_engine_root

    loaded = current_engine_clone()
    if is_engine_root(loaded):
        return sys.executable, loaded
    # A source-side emitter or thin install can bind the same engine/interpreter pair as the door.
    bin_dir = settings_home() / "bin"
    def read_sidecar(name: str) -> str:
        try:
            return (bin_dir / name).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            return ""

    python = Path(read_sidecar(PYTHON_SIDECAR_FILENAME))
    executable = str(python) if python.is_absolute() and python.is_file() else sys.executable
    for value in (os.environ.get("COORDINATOR_DOOR_ENGINE_ROOT", ""), read_sidecar(SIDECAR_FILENAME)):
        root = Path(value)
        if root.is_absolute() and is_engine_root(root):
            return executable, root
    return sys.executable, loaded


@functools.lru_cache(maxsize=8)
def _on_path(name: str, path_env: str) -> bool:
    return shutil.which(name, path=path_env) is not None


def _absent_argv0(match: re.Match) -> bool:
    return not _on_path(match[1], os.environ.get("PATH", ""))


def needs_binding(text: str) -> bool:
    """True when `text` carries a portable engine command, or a bare `python`/`python3` argv0 this host lacks
    (Linux with only `python3`: the bare word is `command not found`). In-process: no spawn."""
    if "python" not in text and "pytest" not in text:
        return False
    return bool(_PORTABLE_MODULE.search(text) or _BARE_PYTEST.search(text)) or any(_absent_argv0(m) for m in _BARE_ARGV0.finditer(text))


SHELLS = ("posix", "powershell")
_NAMES_POWERSHELL = re.compile(r"\bPowerShell (?:call|tool|command)\b|\b(?:with|via|through|using|in) PowerShell\b", re.IGNORECASE)
_NAMES_BASH = re.compile(r"\bBash (?:call|tool)\b|\b(?:with|via|through|using) Bash\b")


def shell_for(text: str, backend: str | None = None) -> str:
    """The shell `text` tells its reader to run commands in: "powershell" only on a Windows host when `text`
    does not name the Bash tool and either names the PowerShell tool or goes to a `WORKER_BACKENDS` backend
    (no Bash tool, so its "native shell" is PowerShell); "posix" otherwise."""
    if os.name == "nt" and not _NAMES_BASH.search(text) and (_NAMES_POWERSHELL.search(text) or backend in WORKER_BACKENDS):
        return "powershell"
    return "posix"


#: A drive-absolute Windows path or a plain flag that neither PowerShell nor Bash needs quoted once its slashes lean forward.
_PLAIN_WINDOWS_WORD = re.compile(r"[A-Za-z]:[\\/][\w.+/\\-]*|--?[A-Za-z][\w-]*", re.ASCII)


def _windows_call(argv: tuple[str, ...]) -> str:
    """`argv` as one command for a Windows worker: unquoted with forward slashes when every word allows it, which
    PowerShell and Git Bash both run, else the PowerShell call operator.
    Trap: a worker told "its own Bash call" runs it in Git Bash, where a leading `&` is a syntax error (exit 2)."""
    if re.match(r"[A-Za-z]:", argv[0]) and all(_PLAIN_WINDOWS_WORD.fullmatch(word) for word in argv):
        return " ".join(word.replace("\\", "/") for word in argv)
    return "& " + " ".join(_ps_literal(word) for word in argv)


def _quoted(value: str, shell: str = "posix") -> str:
    return _windows_call((value,)) if shell == "powershell" else shlex.quote(value)


def bind_engine_commands(
    prompt: str, shell: str | None = None, pytest_command: str | None = None, backend: str | None = None
) -> str:
    """Bind portable module commands at delivery, keeping committed scripts host-neutral. A bare interpreter
    argv0 absent from this host's PATH is bound to the same stamped interpreter. `shell` (one of SHELLS)
    picks the call syntax; None takes `shell_for(prompt, backend)`. `pytest_command` replaces the `<python> -m pytest`
    a bare `pytest` word is bound to."""
    if not needs_binding(prompt):
        return prompt
    if shell is None:
        shell = shell_for(prompt, backend)
    if shell not in SHELLS:
        raise ValueError(f"unknown shell {shell!r}; expected one of {SHELLS}")
    python, root = _engine_command_runtime()
    argv = (python, str(root.joinpath(*_RUNNER_REL)), str(root), "--home", str(settings_home()))
    if shell == "powershell":
        prefix = _windows_call(argv)
    else:
        prefix = shlex.join(argv)
    prompt = _PORTABLE_MODULE.sub(lambda match: f"{prefix} {match[1]}", prompt)
    prompt = _BARE_ARGV0.sub(lambda m: m[0] if not _absent_argv0(m) else _quoted(python, shell), prompt)
    bound = pytest_command if pytest_command is not None else f"{_quoted(python, shell)} -m pytest"
    return _BARE_PYTEST.sub(lambda _m: bound, prompt)


def _ps_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _gated_pytest_command(python: str, gate: dict, shell: str) -> str:
    """The suite-mutex-wrapped `<python> -m pytest` carrying the gate's PYTHONPATH prepend and env keys."""
    env = dict(gate)
    joined = env.pop("PYTHONPATH", "")
    if shell == "powershell":
        parts = []
        if joined:
            parts.append(f"$env:PYTHONPATH={_ps_literal(joined + os.pathsep)} + $env:PYTHONPATH")
        parts += [f"$env:{key}={_ps_literal(value)}" for key, value in env.items()]
        parts.append(f"with-suite-mutex -- {_windows_call((python,))} -m pytest")
        return "; ".join(parts)
    assigns = []
    if joined:
        assigns.append("PYTHONPATH=" + shlex.quote(joined) + "${PYTHONPATH:+" + os.pathsep + "$PYTHONPATH}")
    assigns += [f"{key}={shlex.quote(value)}" for key, value in env.items()]
    return " ".join(["with-suite-mutex -- env", *assigns, shlex.quote(python), "-m pytest"])


def _gate_env_block(repo_root: Path, shell: str) -> tuple[str | None, str]:
    """(gated pytest command or None, block text) for `repo_root`; (None, "") when the repo declares no gate_env."""
    from coordinator_core.ops.dispatch_emit import repo_gate_env

    python = _engine_command_runtime()[0]
    try:
        if repo_gate_env.declared_script(repo_root) is None:
            return None, ""
        gate = repo_gate_env.gate_env_for({}, repo_root, python)
    except repo_gate_env.RepoGateEnvRefused as exc:
        return None, f"GATE ENV REFUSED: {exc.reason}"
    command = _gated_pytest_command(python, gate, shell)
    return command, (
        "GATE ENV. This repo declares a test gate env. Run its tests only as: "
        f"{command} <args>. This governs every other pytest command in this brief."
    )


def with_worker_preamble(backend: str, prompt: str, repo_root: Path | None = None) -> str:
    """Bind engine commands; then PREAMBLE, a blank line and prompt for a codex/agy/grok backend, else prompt.
    A `repo_root` declaring `[tool.coordinator.test_leg].gate_env` appends a GATE ENV block (any backend) and
    binds a bare `pytest` to the gated command; an undeclared or absent root leaves the result unchanged."""
    shell = "powershell" if os.name == "nt" else "posix"
    command, block = _gate_env_block(Path(repo_root), shell) if repo_root is not None else (None, "")
    prompt = bind_engine_commands(prompt, shell, pytest_command=command)
    if block:
        prompt = prompt + "\n\n" + block if prompt else block
    if backend not in WORKER_BACKENDS:
        return prompt
    from coordinator_core.ops.dispatch_emit.ask_contract import SIZING_ASSEMBLE_CMD
    from coordinator_core.ops.dispatch_emit.invoke_form import bind_settings_home

    # A delivered script or staged prompt already holds the host path in place of the portable spelling.
    spellings = [s for s in (SIZING_ASSEMBLE_CMD, bind_settings_home(SIZING_ASSEMBLE_CMD)) if s in prompt]
    if spellings:
        name = "sizing-assemble.exe" if os.name == "nt" else "sizing-assemble"
        command = _quoted((settings_home() / "bin" / name).resolve().as_posix(), shell)
        for spelled in spellings:
            prompt = prompt.replace(spelled, command)
        prompt += "\n\n" + SIZING_USAGE
    if shell == "powershell" and "& '" in prompt:
        prompt += "\n\n" + CALL_OPERATOR_NOTE
    text = PREAMBLE + "\n\n" + prompt
    # Grok allow rules do not expand ${COORDINATOR_SETTINGS_HOME:-...}. Rewrite both
    # the flat and the nested spelling before the worker copies a command.
    if backend == "grok" and os.name != "nt":
        from coordinator_core.ops.dispatch_emit.invoke_form import GROK, render_invoke_for_shell

        text = render_invoke_for_shell(text, GROK, bin_dir=settings_home() / "bin")
    return text


def main(argv: list[str] | None = None) -> int:
    """Print the worker brief composed for an empty prompt; `--backend` defaults to codex, `--repo-root` to the cwd."""
    import argparse

    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("--backend", default="codex")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    args = parser.parse_args(argv)
    print(with_worker_preamble(args.backend, "", repo_root=args.repo_root))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
