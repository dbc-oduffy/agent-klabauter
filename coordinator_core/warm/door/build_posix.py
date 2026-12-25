"""coordinator_core.warm.door.build_posix -- compiles the POSIX (macOS/Linux)
native fast-path client.

VERIFIED ON macOS 2026-08-22: this module built `door_posix.c` on macOS
(arm64, Apple clang 21) with no source edits, and the resulting binary served
a live warm engine. COMPILES ON LINUX (glibc, gcc/clang) -- but only since the
`_POSIX_C_SOURCE` define in `build()` below; before it, `-std=c11` on glibc
failed with undeclared `readlink`/`sigemptyset`/`CLOCK_MONOTONIC`/`O_CLOEXEC`
and the door could not be built there at all. Compiled is not exercised: it
has still not been INVOKED on Linux. See `README-posix.md` for the build
command, what was measured, and what remains unexercised there.

WHY THIS IS A SEPARATE MODULE FROM `build.py` RATHER THAN A BRANCH IN IT.
`build.py` is Windows-shaped end to end -- wide-string placeholders
(`__PYTHON_BIN_W__`), `advapi32`/`shell32` link flags, the `/Brepro` linker
flag its reproducibility claim rests on, and an `.exe` output. A POSIX branch
inside it would have touched every one of those functions while a peer agent
was editing that file, for no reuse beyond `write_sidecar()` -- which this
module imports rather than duplicates, since the sidecar's byte format is the
one thing that genuinely must not drift between the two builders. If the two
ever need to converge, converge on the sidecar contract, not on the compile
step.

WHAT IS DELIBERATELY NOT CLAIMED HERE: reproducibility. `build.py` can assert
that a rebuild from the same `door.c` produces the same bytes, because
`/Brepro` was verified to make that true on Windows. The equivalent on
clang/ld64 is `-Wl,-no_uuid` plus `ZERO_AR_DATE`, neither of which anyone has
checked here -- so this module writes provenance (source hashes, compiler,
version) and makes no reproducibility claim at all, rather than making one
nobody has tested.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from .build import (
    build_attribution,
    default_python_bin,
    source_sha256,
    write_python_sidecar,
    write_sidecar,
)

_HERE = Path(__file__).resolve().parent
_SOURCES = (_HERE / "door_posix.c", _HERE / "door_core.c")
_HEADER = _HERE / "door_core.h"
#: Generated X-macro table of forwarded env-var names, `#include`d by
#: `door_posix.c` (and `door.c`) -- a real compile input, so it belongs in
#: `sources` exactly like `_HEADER`, same reasoning as `build.py ::
#: _ENV_SET_HEADER`.
_ENV_SET_HEADER = _HERE / "door_env_set.h"

#: Filename convention matches `build.py`'s `_PROVENANCE_SUFFIX`.
_PROVENANCE_SUFFIX = ".provenance.json"


def _shell_safe_define(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def image_bakes_interpreter(image: bytes, python_bin: Path | str) -> bool:
    """True when the door `image` holds `python_bin`'s absolute path as a whole
    NUL-delimited C string, so a path that is only the tail of a longer one does
    not match."""
    return b"\0" + os.fsencode(os.path.abspath(python_bin)) + b"\0" in image


def _find_compiler(requested: str | None) -> str:
    if requested:
        found = shutil.which(requested)
        if not found:
            raise SystemExit(f"door build: requested compiler {requested!r} not found on PATH")
        return found
    for candidate in ("clang", "cc", "gcc"):
        found = shutil.which(candidate)
        if found:
            return found
    raise SystemExit(
        "door build: no C compiler found on PATH. On macOS run "
        "`xcode-select --install` to get clang, then re-run this script."
    )


def _compiler_version(compiler_path: str) -> str:
    try:
        proc = subprocess.run(
            [compiler_path, "--version"], capture_output=True, text=True, timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        text = (proc.stdout or proc.stderr or "").strip()
        return (text.splitlines()[0] if text else "") or "(version probe returned nothing)"
    except Exception as exc:  # noqa: BLE001 -- provenance metadata, never fatal
        return f"(version probe failed: {exc!r})"


def _stamp_file_content(engine_root: Path) -> str | None:
    """Stripped `_engine_stamp` under `engine_root`, None when absent."""
    try:
        return (Path(engine_root) / "coordinator_core" / "_engine_stamp").read_text(
            encoding="utf-8"
        ).strip()
    except OSError:
        return None


def write_provenance(
    output: Path, compiler_path: str, engine_root: Path, *,
    image_sha256: str | None = None, engine_stamp: str | None = None,
) -> Path:
    """Records, next to `output`, the SHA-256 of every source file this
    binary was built from plus the compiler and its version -- so a mismatch
    between committed source and a shipped binary is DETECTABLE BY ANYONE
    who rebuilds and compares, rather than a matter of taking anyone's word
    for it (PM ruling, 2026-08-21).

    Unlike `build.py :: write_provenance`, this does NOT underwrite a
    `--verify` rebuild-and-compare: see the module docstring on why no
    reproducibility claim is made for this toolchain.

    `image_sha256` -- same field, same reasoning as `build.py ::
    write_provenance`'s own paragraph on why an input-only record cannot be
    checked against the artifact beside it; not restated here. Same
    keyword contract as `build.py`'s writer too: `build()` computes the
    digest once, so pass it rather than leave it `None` unless you have no
    digest handy.

    `engine_stamp` -- the override when given, else the stripped content of
    `engine_root/coordinator_core/_engine_stamp`."""
    provenance = {
        "engine_stamp": engine_stamp if engine_stamp is not None else _stamp_file_content(engine_root),
        "sources": {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (*_SOURCES, _HEADER, _ENV_SET_HEADER)
        },
        "image_sha256": (
            image_sha256 if image_sha256 is not None
            else hashlib.sha256(output.read_bytes()).hexdigest()
        ),
        "compiler": compiler_path,
        "compiler_version": _compiler_version(compiler_path),
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "platform": sys.platform,
        **build_attribution("coordinator_core.warm.door.build_posix"),
        # Describes THIS ARTIFACT, not the source. It stays False on a fresh
        # build by design: a successful compile is not a successful
        # invocation, and this builder does not invoke what it produces. The
        # SOURCE is no longer unverified -- see the module docstring -- so the
        # note no longer claims it has never run anywhere.
        "verified": False,
        "verified_note": (
            "compiled here, not invoked here. This builder does not exercise "
            "the binary it writes; run the door against a live warm server, "
            "or the read-deadline suite, to establish that -- see "
            "README-posix.md."
        ),
    }
    provenance_path = output.parent / (output.name + _PROVENANCE_SUFFIX)
    provenance_path.write_text(
        json.dumps(provenance, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n"
    )
    return provenance_path


def build(
    engine_root: Path,
    *,
    python_bin: Path | None = None,
    compiler: str | None = None,
    output: Path | None = None,
    engine_stamp: str | None = None,
) -> Path:
    """Compiles the POSIX `door` binary and writes its engine-root and
    interpreter sidecars. `python_bin` (default: `default_python_bin()`) is
    both baked into the image and recorded in `door.python.txt`.

    `engine_root` is written to the sidecar -- the ONLY engine-root source,
    re-read at every invocation of the binary -- and feeds the engine-stamp
    check. It is never baked into the binary or recorded in provenance.

    Refuses an unstamped root up front: the door must be built against a
    published engine, never a live working tree."""
    engine_root = Path(engine_root)
    if not (engine_root / "coordinator_core" / "_engine_stamp").exists():
        raise SystemExit(
            f"door build: {engine_root} carries no coordinator_core/_engine_stamp "
            "-- it is not a published engine root (see warm.engine_root.is_engine_root). "
            "The door must be built against a published engine, never a live working tree."
        )

    python_bin = Path(python_bin) if python_bin is not None else default_python_bin()
    output = Path(output) if output is not None else _HERE / "door"
    compiler_path = _find_compiler(compiler)

    # abspath, never resolve(): following a venv's python symlink bakes the base
    # interpreter, losing the venv's packages.
    resolved_python = os.path.abspath(python_bin)

    output.parent.mkdir(parents=True, exist_ok=True)
    # `-std=c11` selects STRICT ISO C on glibc, which hides every POSIX
    # declaration behind the feature-test macros: `readlink`, `sigemptyset`,
    # `sigaddset`, `CLOCK_MONOTONIC` and `O_CLOEXEC` are all undeclared on
    # Linux even though `<unistd.h>`, `<signal.h>`, `<time.h>` and `<fcntl.h>`
    # are included -- and under C99-and-later rules that is an error, not a
    # warning, so the door did not compile there at all. Darwin's libc exposes
    # them regardless of dialect, which is why macOS never saw it.
    #
    # Restricted to non-Darwin deliberately: on macOS, defining
    # `_POSIX_C_SOURCE` switches the headers INTO strict-POSIX mode and hides
    # the Darwin extensions this file uses under `__APPLE__`
    # (`<mach-o/dyld.h>`'s `_NSGetExecutablePath`). Leaving it undefined there
    # keeps the macOS compile byte-identical.
    # invariant: callers start `output` at any moment, so it is replaced whole. The compiler would remove it first and
    # make it executable last. The name stays: a Mac's linker signs the program with it.
    building = Path(tempfile.mkdtemp(prefix=".door-build-", dir=output.parent))
    os.chmod(building, 0o700)  # trap: a umask that takes the owner's x leaves the linker unable to write here
    built = building / output.name
    posix_source_flags = [] if sys.platform == "darwin" else ["-D_POSIX_C_SOURCE=200809L"]
    cmd = [
        compiler_path,
        "-O2", "-Wall", "-Wextra", "-std=c11", "-pthread",
        *posix_source_flags,
        f'-DPYTHON_BIN="{_shell_safe_define(resolved_python)}"',
        "-o", str(built),
        *[str(path) for path in _SOURCES],
    ]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=120,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0:
            raise SystemExit(
                f"door build: compile failed (exit {proc.returncode})\n"
                f"command: {' '.join(cmd)}\n"
                f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
            )
        os.replace(built, output)
    except subprocess.TimeoutExpired:
        raise SystemExit(f"door build: compile timed out after 120s\ncommand: {' '.join(cmd)}")
    finally:
        shutil.rmtree(building, ignore_errors=True)
    sys.stderr.write(proc.stdout)
    sys.stderr.write(proc.stderr)

    write_sidecar(output, engine_root)
    write_python_sidecar(output, Path(resolved_python))
    image_sha256 = hashlib.sha256(output.read_bytes()).hexdigest()
    write_provenance(
        output, compiler_path, engine_root,
        image_sha256=image_sha256, engine_stamp=engine_stamp,
    )
    return output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Build the POSIX warm-engine door and its engine-root sidecar. "
            "Verified on macOS 2026-08-22; compiles on Linux, not yet invoked there."
        )
    )
    parser.add_argument(
        "engine_root", type=Path,
        help=(
            "Published engine root -- written to the sidecar AND baked as the "
            "fallback default (must carry coordinator_core/_engine_stamp)."
        ),
    )
    parser.add_argument(
        "--python", type=Path, default=None,
        help=(
            "Python interpreter to bake as the fallback runtime (default: the configured "
            "coordinator.python, else this interpreter)."
        ),
    )
    parser.add_argument(
        "--compiler", default=None,
        help="Compiler executable to use (default: auto-detect clang, then cc, then gcc).",
    )
    parser.add_argument(
        "--output", type=Path, default=None,
        help="Output path (default: coordinator_core/warm/door/door).",
    )
    args = parser.parse_args(argv)

    if sys.platform == "win32":
        raise SystemExit(
            "door build_posix: this builds the POSIX door; on Windows use "
            "coordinator_core/warm/door/build.py instead."
        )

    output = build(
        args.engine_root,
        python_bin=args.python,
        compiler=args.compiler,
        output=args.output,
    )
    print(f"door build_posix: wrote {output} (not yet invoked -- see README-posix.md)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
