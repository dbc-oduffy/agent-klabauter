"""Sets up a container in the cloud, before its first session: fetches the newest release's program and runs `cloud-setup`.

The setup texts of cloud environments fetch this file by its address, so it stays as long as one of them does. What the
setup does is the program's: `cloud-setup --help`, and docs/install/cloud-environment.md.
"""
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

RELEASES = os.environ.get("COORDINATOR_RELEASES") or "https://github.com/dbc-oduffy/agent-klabauter"
PROGRAMS = "coordinator_core/native/linux-x64"
FAILED = "The setup of this container failed before it began, so the coordinator is missing here"
TOLD = Path.home() / ".claude" / "rules" / "cloud-session-orientation.md"


def git(*args):
    quiet = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        return subprocess.run(["git", *args], stdin=subprocess.DEVNULL, capture_output=True, env=quiet, timeout=900, check=True).stdout
    except subprocess.CalledProcessError as why:
        raise OSError(f"git {args[0]}: {why.stderr.decode(errors='replace').strip()}") from None


def newest():
    said = git("ls-remote", "--tags", "--refs", RELEASES, "refs/tags/v*").decode()
    tags = re.findall(r"\trefs/tags/(v(\d+)\.(\d+)\.(\d+))$", said, re.M)
    if not tags:
        raise OSError(f"{RELEASES} has no release")
    return max(tags, key=lambda tag: [int(part) for part in tag[1:]])[0]


def fetched():
    tag = newest()
    with tempfile.TemporaryDirectory() as top:
        git("clone", "-q", "--bare", "--depth", "1", "--filter=blob:none", "--branch", tag, RELEASES, top)
        place = Path.home() / ".cache" / "cloud-setup" / tag
        place.mkdir(parents=True, exist_ok=True)
        # The program installs the small starter that lies beside it; without one it puts all of itself into `bin`.
        for name in ("starter", "engine"):
            new = place / f"{name}.new"
            new.write_bytes(git("-C", top, "cat-file", "blob", f"HEAD:{PROGRAMS}/{name}"))
            new.chmod(0o755)
            new.replace(place / name)
    return place / "engine"


def main():
    try:
        program = fetched()
        if TOLD.is_file() and FAILED in TOLD.read_text(encoding="utf-8"):
            TOLD.unlink()
        subprocess.run([program, "cloud-setup", *sys.argv[1:]], stdin=subprocess.DEVNULL, check=False)
    except (OSError, subprocess.SubprocessError) as why:
        print(f"cloud setup: {why}")
        try:
            TOLD.parent.mkdir(parents=True, exist_ok=True)
            TOLD.write_text(f"# Cloud session orientation\n\n{FAILED}: {why}\n", encoding="utf-8")
        except OSError as why:
            print(f"cloud setup: {why}")
    # A setup script that fails keeps the session from starting.
    return 0


if __name__ == "__main__":
    sys.exit(main())
