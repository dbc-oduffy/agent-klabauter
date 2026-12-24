"""Random histories of halted runs: after every step each caller answers with the lookup as it does with the full scan."""

import json
import random
import shutil
import time
from pathlib import Path

import pytest

from coordinator_core.ops import warp_run_deliverable as wrd
from coordinator_core.ops.dispatch_emit import halted_holder_lookup as lookup
from coordinator_core.ops.dispatch_emit import halted_run, halted_withheld_index, hunk_provenance, kept_work

ASKER = "asking-run"
PATHS = ("pkg/a.py", "pkg/b.py", "lib/c.py")
CLAIMS = (*PATHS, "pkg")  # a run may claim the directory over two of them
STEPS = 6


class _Killed(BaseException):
    pass


class _World:
    def __init__(self, root: Path, rng: random.Random, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root, self.rng, self.patch = root, rng, monkeypatch
        for path in PATHS:
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_text("dirty\n", encoding="utf-8")
        (root / ".git").mkdir()
        now = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
        self.runs = [f"warp-x-{now}-00000{n}" for n in range(3)] + ["warp-x-20260101T000000-00000f"]
        self.committed: dict = {}

    def home(self, run: str) -> Path:
        return self.root / "state" / "warp" / run

    def _claim(self) -> str:
        return self.rng.choice(CLAIMS)

    def _records(self, run: str) -> None:
        home, path = self.home(run), self._claim()
        home.mkdir(parents=True, exist_ok=True)
        (home / "manifest.json").write_text(json.dumps({"rows": [{"id": "C1", "writes": [path]}]}), encoding="utf-8")
        kept_work.write(home, {"C1": {"paths": {path: "0" * 40}}}, None)

    def _marker(self, status: str) -> dict:
        return {"status": status, "run_artifacts": {"withheld": {self._claim(): "left in tree"}}}

    def declare(self, run: str) -> None:
        self._records(run)

    def halt(self, run: str) -> None:
        self._records(run)
        halted_run._write(self.home(run), self._marker("halted"))

    def resume(self, run: str) -> None:
        if (self.home(run) / "halted.json").exists():
            halted_run._write(self.home(run), self._marker("resumed"))

    def land(self, run: str) -> None:
        self.home(run).mkdir(parents=True, exist_ok=True)
        halted_run._write(self.home(run), self._marker("landed"))

    def delete(self, run: str) -> None:
        shutil.rmtree(self.home(run), ignore_errors=True)

    def commit(self, run: str) -> None:
        if self.home(run).is_dir():
            self.committed[run] = {f.name: f.read_bytes() for f in self.home(run).iterdir() if f.is_file()}

    def restore(self, run: str) -> None:
        """As `git restore`: each file that differs is unlinked and created anew under its own name."""
        for name, data in self.committed.get(run, {}).items():
            file = self.home(run) / name
            if file.exists() and file.read_bytes() == data:
                continue
            file.parent.mkdir(parents=True, exist_ok=True)
            file.unlink(missing_ok=True)
            file.write_bytes(data)

    def rewrite_in_place(self, run: str) -> None:
        file = self.home(run) / self.rng.choice(["halted.json", "manifest.json", "kept.json"])
        if file.exists():
            other = self.rng.choice(PATHS)
            text = file.read_text(encoding="utf-8")
            for path in PATHS:
                text = text.replace(path, other)
            with open(file, "r+", encoding="utf-8") as fh:
                fh.truncate()
                fh.write(text)

    def kill_marker_write(self, run: str) -> None:
        """The writer dies with the marker half written."""
        self.home(run).mkdir(parents=True, exist_ok=True)
        text = json.dumps(self._marker("halted"))
        (self.home(run) / "halted.json").write_text(text[: self.rng.randrange(1, len(text))], encoding="utf-8")

    def kill_before_the_index_entry(self, run: str) -> None:
        def killed(*_a, **_k) -> None:
            raise _Killed

        self._records(run)
        with self.patch.context() as patch:
            patch.setattr(halted_run, "_index_call", killed)
            patch.setattr(halted_withheld_index, "record_claim", killed)
            with pytest.raises(_Killed):
                halted_run._write(self.home(run), self._marker("halted"))

    def kill_lookup_write(self, run: str) -> None:
        """A reader dies before it stores what it read, or leaves the state file cut short."""
        def killed(*_a, **_k) -> None:
            raise _Killed

        self.halt(run)
        with self.patch.context() as patch:
            patch.setattr(lookup, "atomic_write_bytes", killed)
            try:
                lookup.candidates(self.root, PATHS)
            except _Killed:
                pass
        if self.rng.random() < 0.3:
            file = self.root / lookup.LOOKUP_DIR / lookup.STATE_FILE
            file.write_bytes(file.read_bytes()[: self.rng.randrange(0, 40)])


OPS = [
    "declare", "halt", "halt", "resume", "resume", "land", "delete", "commit", "restore", "restore",
    "rewrite_in_place", "kill_marker_write", "kill_before_the_index_entry", "kill_lookup_write",
]


def _answers(root: Path) -> dict:
    return {
        "claims": wrd.halted_run_write_claims(root, PATHS, exclude_run=None),
        "resumed": {p: hunk_provenance._resumed_holder(root, ASKER, p) for p in PATHS},
    }


@pytest.mark.parametrize("seeds", [
    pytest.param(range(20), id="first-20"),
    pytest.param(range(20, 110), id="next-90", marks=pytest.mark.cadence),
    pytest.param(range(110, 200), id="last-90", marks=pytest.mark.cadence),
])
def test_every_answer_equals_the_full_scan_after_each_random_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seeds: range,
) -> None:
    monkeypatch.setattr(lookup, "_start_rebuild", lambda root: None)
    narrowed = held = 0
    for seed in seeds:
        rng = random.Random(seed)
        world = _World(tmp_path / str(seed), rng, monkeypatch)
        halted_withheld_index.rebuild(world.root)
        lookup.rebuild(world.root)
        history = []
        for _ in range(STEPS):
            op, run = rng.choice(OPS), rng.choice(world.runs)
            history.append((op, run))
            getattr(world, op)(run)
            narrowed += lookup.candidates(world.root, PATHS) is not None
            with_lookup = _answers(world.root)
            with monkeypatch.context() as patch:
                patch.setattr(lookup, "candidates", lambda *a, **k: None)
                scanned = _answers(world.root)
            assert with_lookup == scanned, (seed, history)
            held += any(scanned["resumed"].values()) + bool(scanned["claims"])
            while not lookup.build_pass(world.root):
                pass
    # The comparison proves nothing when the lookup never answered or nobody ever held a path.
    steps = len(seeds) * STEPS
    assert narrowed > steps * 0.8 and held > steps * 0.3, (narrowed, held)
