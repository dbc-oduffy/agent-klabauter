"""Build `subscription-allowance` for every platform into `prebuilt/`. Needs cargo and the four Rust targets.

The Python engine ships it. In the Rust engine the same work is a part of `agent-klabauter`, so this tree has the crate without the program:
it is built from `SOURCE`, the last commit that has it.

Usage: python3 -m coordinator_core.subscriptions.build   (from the repo root, on a Mac with mingw-w64)
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

from coordinator_core.subscriptions.program import PREBUILT, TARGETS, files
from coordinator_core.win_portability import no_console_creationflags, run_forwarding

REPO = Path(__file__).resolve().parents[2]
CRATE = "crates/agent-klabauter-allowance"
SOURCE = "41ce41cbc77"
PROVENANCE = PREBUILT / "provenance.json"
_LINKERS = {"x86_64-unknown-linux-musl": "rust-lld", "x86_64-pc-windows-gnu": "x86_64-w64-mingw32-gcc"}


def programs() -> dict[str, str]:
    """SHA-256 of every prebuilt program."""
    found = [PREBUILT / target / name for target in sorted(set(TARGETS.values())) for name in files(target)]
    return {p.relative_to(PREBUILT).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in found}


def main() -> int:
    with tempfile.TemporaryDirectory() as folder:
        return _build(Path(folder))


def _build(folder: Path) -> int:
    quiet = no_console_creationflags()
    packed = subprocess.run(["git", "archive", SOURCE, CRATE], cwd=REPO, capture_output=True, check=True, **quiet).stdout
    tarfile.open(fileobj=io.BytesIO(packed)).extractall(folder, filter="data")
    crate = folder / CRATE
    out = Path(os.environ.get("CARGO_TARGET_DIR") or folder / "target")
    targets = sorted(set(TARGETS.values()))
    env = {**os.environ, "CARGO_TARGET_DIR": str(out)}
    # A path of the building box must not reach a published program.
    env["RUSTFLAGS"] = " ".join(
        f"--remap-path-prefix={old}={new}"
        for old, new in ((env.get("CARGO_HOME") or str(Path.home() / ".cargo"), "cargo"), (str(crate), "agent-klabauter-allowance")))
    for target, linker in _LINKERS.items():
        env[f"CARGO_TARGET_{target.upper().replace('-', '_')}_LINKER"] = linker
    run_forwarding(["cargo", "build", "--release", "--locked", "--bins", *(f"--target={target}" for target in targets)],
                   stdout=sys.stdout, stderr=sys.stderr, cwd=crate, env=env, check=True, **quiet)
    for target in targets:
        for name in files(target):
            dest = PREBUILT / target / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(out / target / "release" / name, dest)
            dest.chmod(0o755)
    rustc = subprocess.run(["rustc", "--version"], capture_output=True, text=True, check=True, **quiet)
    record = {"rustc": rustc.stdout.strip(), "commit": SOURCE, "programs": programs()}
    PROVENANCE.write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(f"built {len(record['programs'])} programs into {PREBUILT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
