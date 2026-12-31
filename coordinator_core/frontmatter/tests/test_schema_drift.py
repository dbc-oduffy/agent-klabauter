"""The gating schema tamper-check reads a SET of schemas in constant spawns.

`check_schema_drift` used to spawn a `git show` per schema, and the revendor
script's `_verify` looped it, so verifying N schemas cost N+ processes. The read
now goes through `check_schema_drift_batch` (one `git cat-file --batch` for the whole set),
and `check_schema_drift` is its one-element call.

Pinned here: the spawn count does not grow with N, and the verdict vocabulary the
per-call form had survives -- drift is a per-entry `SchemaDriftError`, a comparison
that never ran (unusable clone, batch not completed) raises one
`SchemaProbeUnavailableError` for the whole set, and neither is ever reported for a
schema that matched.

Every test builds a throwaway DoE clone under tmp_path; nothing touches the real
vendored schemas.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.frontmatter.schema_validate import (
    SchemaDriftError,
    SchemaProbeUnavailableError,
    check_schema_drift,
    DIRECTION_BOTH,
    DIRECTION_WE_AHEAD,
    DIRECTION_WE_BEHIND,
    check_schema_drift_advisory,
    check_schema_drift_batch,
)
from coordinator_core.testing import git_setup
from coordinator_core.git_scope import reset_foreign_repo_probe_memo
from coordinator_core.win_portability import no_console_creationflags

# Spawns a real external process; runs at cadence gates, not per-commit.
pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
    pytest.mark.usefixtures("widened_foreign_git_timeout"),
]

_NAMES = ("handoff.schema.json", "plan.schema.json", "lesson.schema.json")
_REVENDOR = Path(__file__).resolve().parents[3] / "bin" / "agent-klabauter-revendor-schema.py"


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
        stdin=subprocess.DEVNULL,
        **no_console_creationflags(),
    ).stdout.strip()


def _put(path: Path, text: str) -> None:
    """Write LF bytes: `write_text` would translate to CRLF on Windows and blur the CRLF-vs-LF cases."""
    path.write_bytes(text.encode("utf-8"))


def _body(marker: str) -> str:
    return json.dumps({"title": marker}, indent=2) + "\n"


@pytest.fixture()
def fake_doe(tmp_path: Path) -> Path:
    if shutil.which("git") is None:
        pytest.skip("git not available")
    reset_foreign_repo_probe_memo()
    repo = tmp_path / "DoE-fake"
    (repo / "coordinator" / "schemas").mkdir(parents=True)
    for name in _NAMES:
        _put(repo / "coordinator" / "schemas" / name, _body(name))
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "schema drift test")
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    return repo


@pytest.fixture()
def vendored(tmp_path: Path) -> list[Path]:
    directory = tmp_path / "vendored"
    directory.mkdir()
    paths = []
    for name in _NAMES:
        path = directory / name
        _put(path, _body(name))
        paths.append(path)
    return paths


@pytest.fixture()
def spawns(monkeypatch, fake_doe) -> list[list[str]]:
    # Depends on fake_doe so the repo's own setup git calls are not counted.
    seen: list[list[str]] = []
    real_run = subprocess.run

    def counting_run(argv, *args, **kwargs):  # type: ignore[no-untyped-def]
        seen.append(list(argv))
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", counting_run)
    return seen


def _pairs(paths, ref="HEAD"):
    return [(path, ref) for path in paths]


def test_matching_set_is_green_for_every_entry(fake_doe, vendored) -> None:
    assert check_schema_drift_batch(_pairs(vendored), fake_doe) == [None] * len(vendored)


def test_a_tampered_schema_fails_alone(fake_doe, vendored) -> None:
    _put(vendored[1], _body("tampered"))

    results = check_schema_drift_batch(_pairs(vendored), fake_doe)

    assert results[0] is None and results[2] is None
    assert type(results[1]) is SchemaDriftError
    assert "diverges" in str(results[1])


def test_a_path_absent_at_ref_is_a_finding_not_a_could_not_check(fake_doe, vendored) -> None:
    stray = vendored[0].parent / "stray.schema.json"
    _put(stray, _body("stray"))

    results = check_schema_drift_batch(_pairs([vendored[0], stray]), fake_doe)

    assert results[0] is None
    assert type(results[1]) is SchemaDriftError
    assert not isinstance(results[1], SchemaProbeUnavailableError)


def test_an_unknown_ref_is_a_finding_for_every_entry(fake_doe, vendored) -> None:
    results = check_schema_drift_batch(_pairs(vendored, "no-such-ref"), fake_doe)

    assert [type(r) for r in results] == [SchemaDriftError] * len(vendored)


def test_a_pinned_ref_compares_against_the_pin_not_head(fake_doe, vendored) -> None:
    pin = _git(fake_doe, "rev-parse", "HEAD")
    _put(fake_doe / "coordinator" / "schemas" / _NAMES[0], _body("moved"))
    _git(fake_doe, "commit", "-qam", "DoE moves on")

    assert check_schema_drift_batch(_pairs(vendored, pin), fake_doe) == [None] * len(vendored)
    assert isinstance(check_schema_drift_batch(_pairs(vendored, "HEAD"), fake_doe)[0], SchemaDriftError)


def test_crlf_blob_against_lf_copy_is_not_tamper(fake_doe, vendored) -> None:
    blob = fake_doe / "coordinator" / "schemas" / _NAMES[0]
    blob.write_bytes(_body(_NAMES[0]).replace("\n", "\r\n").encode("utf-8"))
    _git(fake_doe, "commit", "-qam", "crlf")

    assert check_schema_drift_batch(_pairs([vendored[0]]), fake_doe) == [None]


def test_unusable_clone_raises_could_not_check_for_the_whole_set(tmp_path, vendored) -> None:
    with pytest.raises(SchemaProbeUnavailableError, match="NOT a drift finding"):
        check_schema_drift_batch(_pairs(vendored), tmp_path / "not-a-repo")


def test_a_batch_that_did_not_complete_raises_could_not_check(
    monkeypatch, fake_doe, vendored
) -> None:
    monkeypatch.setattr(
        "coordinator_core.frontmatter.schema_validate.scoped_cat_file_batch",
        lambda *_a, **_k: None,
    )

    with pytest.raises(SchemaProbeUnavailableError, match="NOT a drift finding"):
        check_schema_drift_batch(_pairs(vendored), fake_doe)


def test_mixed_refs_resolve_in_one_batch(spawns, fake_doe, vendored) -> None:
    pin = _git(fake_doe, "rev-parse", "HEAD")
    _put(fake_doe / "coordinator" / "schemas" / _NAMES[0], _body("moved"))
    _git(fake_doe, "commit", "-qam", "DoE moves on")
    spawns.clear()
    reset_foreign_repo_probe_memo()

    results = check_schema_drift_batch(
        [(vendored[0], pin), (vendored[1], "HEAD")], fake_doe
    )

    assert results == [None, None]
    assert len([argv for argv in spawns if "cat-file" in argv]) == 1


def test_single_form_raises_what_the_batch_returns(fake_doe, vendored) -> None:
    check_schema_drift(vendored[0], fake_doe)
    _put(vendored[0], _body("tampered"))

    with pytest.raises(SchemaDriftError, match="diverges"):
        check_schema_drift(vendored[0], fake_doe)


def test_empty_set_spawns_nothing(spawns, fake_doe) -> None:
    assert check_schema_drift_batch([], fake_doe) == []
    assert spawns == []


def test_spawn_count_does_not_grow_with_the_set(spawns, fake_doe, vendored) -> None:
    check_schema_drift_batch(_pairs(vendored[:1]), fake_doe)
    after_one = len(spawns)
    reset_foreign_repo_probe_memo()
    check_schema_drift_batch(_pairs(vendored), fake_doe)

    assert len(spawns) - after_one == after_one, (
        f"{len(vendored)} schemas cost {len(spawns) - after_one} spawns against "
        f"{after_one} for one: {spawns[after_one:]}"
    )


def _record_base(fake_doe: Path, vendored: list[Path]) -> None:
    manifest = {
        path.name: {
            "doe_commit": _git(fake_doe, "rev-parse", "HEAD"),
            "blob": _git(fake_doe, "rev-parse", f"HEAD:coordinator/schemas/{path.name}"),
        }
        for path in vendored
    }
    (vendored[0].parent / "vendored-from.json").write_text(json.dumps(manifest), encoding="utf-8")


def _doe_edit(fake_doe: Path, marker: str) -> None:
    _put(fake_doe / "coordinator" / "schemas" / _NAMES[0], _body(marker))
    _git(fake_doe, "commit", "-qam", "DoE moves on")


def test_doe_only_edit_against_recorded_base_says_re_vendor(fake_doe, vendored) -> None:
    _record_base(fake_doe, vendored)
    _doe_edit(fake_doe, "doe rewrote this")

    error = check_schema_drift_batch(_pairs(vendored), fake_doe)[0]

    assert "Re-vendor: python3 bin/agent-klabauter-revendor-schema.py handoff.schema.json" in str(error)
    assert "Both sides" not in str(error)


def test_local_only_edit_against_recorded_base_says_memo_doe(fake_doe, vendored) -> None:
    _record_base(fake_doe, vendored)
    _put(vendored[0], _body("local edit"))

    error = check_schema_drift_batch(_pairs(vendored), fake_doe)[0]

    assert "Memo DoE" in str(error)
    assert "Re-vendor:" not in str(error)


def test_both_sides_edited_against_recorded_base_says_reconcile(fake_doe, vendored) -> None:
    _record_base(fake_doe, vendored)
    _doe_edit(fake_doe, "doe edit")
    _put(vendored[0], _body("local edit"))

    error = check_schema_drift_batch(_pairs(vendored), fake_doe)[0]

    assert "Both sides changed since the recorded base" in str(error)


def test_no_manifest_entry_says_direction_unknown(fake_doe, vendored) -> None:
    _doe_edit(fake_doe, "doe edit")

    error = check_schema_drift_batch(_pairs(vendored), fake_doe)[0]

    assert "Direction unknown" in str(error)
    assert "Both sides" not in str(error)


def test_base_read_adds_no_spawn(spawns, fake_doe, vendored) -> None:
    _record_base(fake_doe, vendored)
    _doe_edit(fake_doe, "doe edit")
    spawns.clear()
    reset_foreign_repo_probe_memo()

    check_schema_drift_batch(_pairs(vendored), fake_doe)

    assert len([argv for argv in spawns if "cat-file" in argv]) == 1
    assert len(spawns) == 2, spawns


def _record_mirror(fake_doe: Path, vendored: list[Path], scrubbed_marker: str) -> None:
    """Manifest as the mirror carries it: base blob plus the blob of the scrubbed local bytes."""
    _record_base(fake_doe, vendored)
    manifest_path = vendored[0].parent / "vendored-from.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    _put(vendored[0], _body(scrubbed_marker))
    data = vendored[0].read_bytes()
    manifest[vendored[0].name]["mirror_blob"] = hashlib.sha1(
        b"blob %d\0" % len(data) + data
    ).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")


def test_scrubbed_local_matching_mirror_blob_with_unmoved_doe_is_green(fake_doe, vendored) -> None:
    _record_mirror(fake_doe, vendored, "scrubbed")

    assert check_schema_drift_batch(_pairs(vendored), fake_doe) == [None] * len(vendored)


def test_scrubbed_local_with_moved_doe_says_re_vendor(fake_doe, vendored) -> None:
    _record_mirror(fake_doe, vendored, "scrubbed")
    _doe_edit(fake_doe, "doe rewrote this")

    error = check_schema_drift_batch(_pairs(vendored), fake_doe)[0]

    assert "Re-vendor: python3 bin/agent-klabauter-revendor-schema.py handoff.schema.json" in str(error)
    assert "Memo DoE" not in str(error)


def test_edited_scrubbed_local_still_reports_drift(fake_doe, vendored) -> None:
    _record_mirror(fake_doe, vendored, "scrubbed")
    _put(vendored[0], _body("scrubbed and then edited"))

    error = check_schema_drift_batch(_pairs(vendored), fake_doe)[0]

    assert "Memo DoE" in str(error)


def test_mirror_blob_without_base_blob_is_not_trusted(fake_doe, vendored) -> None:
    _record_mirror(fake_doe, vendored, "scrubbed")
    manifest_path = vendored[0].parent / "vendored-from.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    del manifest[vendored[0].name]["blob"]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    assert check_schema_drift_batch(_pairs(vendored), fake_doe)[0] is not None


def _load_revendor():
    spec = importlib.util.spec_from_file_location("agent_klabauter_revendor_schema", _REVENDOR)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # @dataclass resolves annotations through sys.modules
    spec.loader.exec_module(module)
    return module


def test_revendor_verify_costs_one_batch_not_one_read_per_schema(
    spawns, fake_doe, vendored
) -> None:
    revendor = _load_revendor()
    pin = _git(fake_doe, "rev-parse", "HEAD")
    plans = [
        SimpleNamespace(name=path.name, vendored_path=path, pin_tracked=index == 0)
        for index, path in enumerate(vendored)
    ]
    _put(vendored[2], _body("tampered"))

    failures = revendor._verify(plans, fake_doe, pin)

    assert len(failures) == 1 and failures[0].startswith(f"{_NAMES[2]} (against HEAD)")
    cat_file_spawns = [argv for argv in spawns if "cat-file" in argv]
    assert len(cat_file_spawns) == 1, cat_file_spawns
    assert not [argv for argv in spawns if "show" in argv]


def test_advisory_reads_direction_from_the_recorded_base(fake_doe, vendored) -> None:
    _record_base(fake_doe, vendored)
    _doe_edit(fake_doe, "doe edit")
    assert check_schema_drift_advisory(vendored[0], fake_doe)["direction"] == DIRECTION_WE_BEHIND

    _put(vendored[0], _body("local edit"))
    assert check_schema_drift_advisory(vendored[0], fake_doe)["direction"] == DIRECTION_BOTH


def test_advisory_local_only_edit_is_we_are_ahead(fake_doe, vendored) -> None:
    _record_base(fake_doe, vendored)
    _put(vendored[0], _body("local edit"))

    assert check_schema_drift_advisory(vendored[0], fake_doe)["direction"] == DIRECTION_WE_AHEAD


def test_advisory_without_a_base_is_direction_unknown(fake_doe, vendored) -> None:
    _doe_edit(fake_doe, "doe edit")

    result = check_schema_drift_advisory(vendored[0], fake_doe)

    assert result["diverged"] is True and result["direction"] is None
    assert "direction unknown" in result["detail"]


def test_advisory_base_read_adds_no_spawn(spawns, fake_doe, vendored) -> None:
    _record_base(fake_doe, vendored)
    _doe_edit(fake_doe, "doe edit")
    spawns.clear()
    reset_foreign_repo_probe_memo()

    check_schema_drift_advisory(vendored[0], fake_doe)

    assert len(spawns) == 2, spawns
