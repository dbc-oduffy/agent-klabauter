"""Render an engine module command for a runtime prompt or a portable script."""
import shlex
from pathlib import Path
from typing import Optional

OVERLAY_VERIFY_MODULE = "coordinator_core.ops.dispatch_emit.clean_overlay_verify"


#: Every character PowerShell reads as a single-quote delimiter: U+0027 and the typographic U+2018..U+201B family.
POWERSHELL_QUOTE_CHARS = "'\u2018\u2019\u201a\u201b"
_POWERSHELL_DOUBLING = {ord(c): c + c for c in POWERSHELL_QUOTE_CHARS}


def powershell_quote(value: str) -> str:
    """`value` as one PowerShell single-quoted literal: each quote character doubled, nothing else changed."""
    return "'" + value.translate(_POWERSHELL_DOUBLING) + "'"


def engine_module_command(module: str, repo_root: str, args: str = "", *, portable: bool = False,
                          shell: Optional[str] = None) -> str:
    """`<engine interpreter> -m <module> <args>` for a command an agent runs to reach `coordinator_core`.
    The interpreter is the repo's resolvable pin, else this process's own absolute `sys.executable`; never a
    bare `python`, which on a host whose PATH python lacks `coordinator_core` fails before the module runs.
    A shell command runs `coordinator_core/run_engine_module.py` with the engine checkout as argv, so the module imports
    from a consumer repo cwd; the non-shell form names the checkout by `PYTHONPATH`.
    Trap: both carry host paths; `portable` drops them for text inside a committed emitted script, which carries
    no host path (`test_emitted_script_carries_no_host_path`), leaving a bare `python` that needs `coordinator_core` importable."""
    from coordinator_core.ops.dispatch_emit.clean_overlay_verify import engine_python_command

    if portable:
        return f"python -m {module}" + (f" {args}" if args else "")
    engine_root = Path(__file__).resolve().parents[3].as_posix()
    if shell is not None:
        python = engine_python_command(Path(repo_root))
        script = f"{engine_root}/coordinator_core/run_engine_module.py"
        if shell == "powershell":
            quote = powershell_quote
            executable = "& " + " ".join(quote(part) for part in shlex.split(python))
        else:
            quote = shlex.quote
            executable = python
        call = f"{executable} {quote(script)} {quote(engine_root)} {quote(module)}"
        return call + (f" {args}" if args else "")
    # trap: python -m prepends cwd ahead of PYTHONPATH unless -P is passed, shadowing engine_root in older agent-klabauter trees.
    return (
        f'PYTHONPATH="{engine_root}" {engine_python_command(Path(repo_root))} -P -m {module}'
        + (f" {args}" if args else "")
    )
