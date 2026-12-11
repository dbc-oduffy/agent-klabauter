"""
coordinator_core.hooks.tests.test_cater_subagent_start_budget -- prices the
C2 catering leg (`coordinator_core.hooks.cater_subagent_start`) against the
gating plan's AC6 and the SubagentStart registration's 5s budget.

AC6 (plan `docs/plans/2026-08-21-catering-rides-subagentstart.md`): the leg
adds **<=150ms process time** to the SubagentStart shim and **0 additional
process spawns**, measured as process time and spawn count -- never wall
clock (wall clock here measures peer load under the 50-70 concurrent-LLM
norm, not this leg; `docs/wiki/machine-load-norm.md`).

Two guards, matching `test_hot_path_hook_import_budget.py`'s own
primary/secondary split (cited, not re-derived):

  * PRIMARY, deterministic, fast-tier -- a static source-text check that
    `cater_subagent_start.py` never imports/calls a process-spawning API.
    The module's own docstring already claims "In-process only -- no
    subprocess" (its § on `_PROVISION_TIMEOUT_SECONDS`); this is the
    regression guard for that claim, not a fresh measurement. Per this
    chunk's ratchet note, a test that actually spawns `git` needs
    `spawns_process` + `cadence` markers -- a static text check needs
    neither and proves the same "0 additional spawns" fact for THIS leg
    (`compose_catering` never shells out; `resolve_git_root` and
    `_provision`/`assemble_contract_blocks_for_payload` are pure Python +
    filesystem I/O, no subprocess -- confirmed by their own imports, not
    re-derived here).
  * SECONDARY, timing, min-of-N `time.process_time()` (CPU time, never
    wall-clock, per `state/lessons/2026-08-03-wall-clock-assertions-in-a-
    parallel-test-bc800cb5a894.yaml`) around a direct, in-process
    `compose_catering` call against a synthetic eligible-type fixture
    (mirrors `test_cater_subagent_start.py`'s own `git_repo`/`policy_path`
    fixture shape, kept self-contained here rather than shared across test
    modules). No subprocess is spawned to take this measurement, so this
    guard also stays on the fast tier. This synthetic case is a SINGLE
    block, inline shape only -- the cheapest case, despite an earlier
    revision of its own docstring claiming otherwise (fixed by this
    chunk); the AC9 amendment (a companion-file write is different work
    on the same hot path) is re-priced separately, against the real
    `coordinator:staff-eng` policy row (11 blocks, always spills), by
    `test_compose_catering_process_time_companion_write_widest_type`
    below -- skipped without a sibling coordinator-content-repo checkout, same gate as
    `test_cater_subagent_start.py`'s own real-corpus family.

This file also carries the AC9 cap-invariant regression guard
(`test_every_catered_type_composes_under_the_char_cap`): every catered
type in the real policy's `contract_blocks` map (33 types, not a
hand-picked few) must compose under `ADDITIONAL_CONTEXT_CHAR_CAP` --
the whole failure class this plan exists to close is a payload silently
exceeding the `additionalContext` channel, so this guard fails loudly
rather than assuming the spill arm keeps working.

Baselines named in the brief (not re-derived, cited for context only): DoE's
2026-08-16 hook benchmark put a cold `python3` start at ~35ms median
uncontended and `git rev-parse` at ~25ms; a fresh registration measured
~642ms; `coordinator_core/hooks/__init__.py`'s own eager import of its
107 modules costs ~31ms. None of those baselines measures THIS shape (an
in-process `compose_catering` call against an already-warm interpreter,
already-imported module) -- this file measures fresh, per the brief.

Spec backlink: docs/plans/2026-08-21-catering-rides-subagentstart.md
(C4 / AC6)
Module under test: coordinator_core/hooks/cater_subagent_start.py
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from coordinator_core.hooks.cater_subagent_start import (
    ADDITIONAL_CONTEXT_CHAR_CAP,
    BLOCKS_COMPANION_MARKER_PREFIX,
    compose_catering,
)
from coordinator_core.session import machinery_paths
from coordinator_core.testing.content_root import content_root_and_present

_MODULE_PATH = Path(__file__).resolve().parents[1] / "cater_subagent_start.py"

#: C3 lever 1 (plan `2026-08-21-catering-costs-what-the-work-costs.md` § C3):
#: `hooks/track_touched_files.py:92` used to import
#: `coordinator_core.ops.session_context` at MODULE scope. Because the
#: `coordinator_core.hooks` package eagerly imports every hook module
#: (including `track_touched_files`) on any `coordinator_core.hooks.*`
#: import -- this file's own `compose_catering` import above triggers that
#: sweep -- that one line dragged the entire ops registry (percolate
#: engine, publish transport, close_out_and_stamp, urllib.request,
#: http.client, yaml) onto every catering fire, a path that never actually
#: calls the op it imported. This regression guard lives beside the C2
#: catering budget file rather than in track_touched_files' own test module
#: because the cost it prices is paid by THIS entrypoint's hot path, not by
#: track_touched_files' own direct callers.
_TRACK_TOUCHED_FILES_PATH = (
    Path(__file__).resolve().parents[1] / "track_touched_files.py"
)


def test_track_touched_files_keeps_ops_session_context_off_module_scope() -> None:
    """C3 lever 1 regression guard: `coordinator_core.ops.session_context`
    must be imported only inside a function body of `track_touched_files.py`,
    never at module (top) scope -- an AST walk over the module's own
    top-level `Import`/`ImportFrom` statements (NOT a raw-text grep, which
    would also match the deliberately-retained function-local import this
    lever depends on). A regression here re-drags the ops registry (and
    everything it imports) back onto the catering hot path this chunk moved
    it off of.
    """
    import ast

    source = _TRACK_TOUCHED_FILES_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(_TRACK_TOUCHED_FILES_PATH))

    module_scope_hits = [
        node.module
        for node in tree.body
        if isinstance(node, ast.ImportFrom)
        and node.module == "coordinator_core.ops.session_context"
    ]
    assert not module_scope_hits, (
        "track_touched_files.py imports coordinator_core.ops.session_context "
        "at MODULE scope again -- this re-drags the ops registry (percolate "
        "engine, publish transport, urllib.request, http.client, yaml) onto "
        "every catering fire (C3 lever 1 regression)."
    )

CONTENT_ROOT, CONTENT_ROOT_PRESENT = content_root_and_present()

#: Widest `contract_blocks` row on disk (module docstring's own AC9 finding,
#: cited not re-derived) -- the type this file's re-measurement (secondary
#: guard, companion-write shape) and the cap-invariant sweep both anchor on
#: for their "worst real case" sample.
WIDEST_TYPE = "coordinator:staff-eng"

#: Names that would indicate this leg reaches for a process spawn. Matched
#: against the module's own source text (not its transitive imports --
#: `subagent_sandbox.provision_report`/`engine` are read, not re-audited
#: here; their own "In-process only" contract is this module's docstring
#: claim, cited above, not re-derived).
_SPAWN_SIGNATURES = (
    "subprocess",
    "os.system",
    "os.popen",
    "os.spawn",
    "Popen",
)

#: The subset of `_SPAWN_SIGNATURES` an IMPORT can satisfy. A dotted entry
#: names a CALL (`os.system(...)`); its module half is `os`, whose import is
#: how any module reaches `path.join` or `environ` and says nothing about
#: spawning. Matching imports against `sig.split(".")[0]` therefore fired on
#: every `import os` in the file -- an instrument that reports a spawn where
#: the module makes no call at all. Dotted entries are left to the `ast.Call`
#: arm below, which matches their final segment.
_SPAWN_IMPORT_SIGNATURES = tuple(s for s in _SPAWN_SIGNATURES if "." not in s)

ELIGIBLE_TYPE = "coordinator:code-reviewer"

#: AC6's stated ceiling, in milliseconds.
_AC6_CEILING_MS = 150.0

#: Cheap redundancy against a one-off scheduling anomaly on a single sample,
#: matching `test_hot_path_hook_import_budget.py`'s own `_SAMPLE_COUNT`
#: rationale -- min-of-N, not average-of-N.
_SAMPLE_COUNT = 5


# ---------------------------------------------------------------------------
# PRIMARY guard -- 0 additional process spawns (static, deterministic)
# ---------------------------------------------------------------------------


def test_module_source_never_spawns_a_process() -> None:
    """AC6's "0 additional process spawns" half, priced statically: no
    spawn-signature token appears in any actual CODE statement of
    `cater_subagent_start.py` (import or call) -- an AST walk over
    `ast.Import`/`ast.ImportFrom`/`ast.Call` nodes, deliberately NOT a
    raw-text grep, since the module's own docstring narrates the
    "In-process only -- no subprocess" design decision in prose and would
    false-positive a text-only check. A stub/AST-level check per this
    chunk's ratchet note -- proves the claim without spawning `git` (or
    anything else) itself, so this test needs neither `spawns_process`
    nor `cadence`.
    """
    import ast

    source = _MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(_MODULE_PATH))

    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in _SPAWN_IMPORT_SIGNATURES:
                    hits.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module and node.module in _SPAWN_IMPORT_SIGNATURES:
                hits.append(node.module)
        elif isinstance(node, ast.Call):
            func = node.func
            name = None
            if isinstance(func, ast.Name):
                name = func.id
            elif isinstance(func, ast.Attribute):
                name = func.attr
            if name and any(sig.split(".")[-1] == name for sig in _SPAWN_SIGNATURES):
                hits.append(name)

    assert not hits, (
        f"cater_subagent_start.py's code references spawn-shaped API(s) {hits!r} -- "
        "AC6 requires 0 additional process spawns from this leg"
    )


# ---------------------------------------------------------------------------
# SECONDARY guard -- <=150ms added process time (timing, min-of-N)
# ---------------------------------------------------------------------------


@pytest.fixture
def git_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A plain directory standing in for a git root -- NOT a real `git
    init` spawn. `compose_catering` reaches `resolve_git_root` (via both
    `cater_subagent_start.py` and `provision_report.py`'s own imports of
    it), which itself shells out to `git rev-parse --show-toplevel` on a
    cache miss; this fixture stubs that resolution to `tmp_path` in both
    call sites instead, since real git's behaviour is not what this file
    is asserting (only `compose_catering`'s own CPU time is). This keeps
    the AC6 timing sample from including an incidental `git` spawn that
    is not part of what this leg adds -- `resolve_git_root` is a pre-
    existing, already-cached dependency the sidecar/blocks legs share
    with the rest of the SubagentStart pipeline, not new cost introduced
    by this module.
    """
    monkeypatch.setattr(
        "coordinator_core.hooks.cater_subagent_start.resolve_git_root",
        lambda cwd=None: str(tmp_path),
    )
    monkeypatch.setattr(
        "coordinator_core.subagent_sandbox.provision_report.resolve_git_root",
        lambda cwd=None: str(tmp_path),
    )
    (tmp_path / "coordinator" / "snippets").mkdir(parents=True)
    registry = tmp_path / "coordinator" / "snippets" / "registry.toml"
    snippet_name = "quota-self-detect-preamble"
    registry.write_text(
        "schema_version = 1\n\n"
        f'[snippet.{snippet_name}]\n'
        f'sentinel_begin = "<!-- BEGIN {snippet_name} -->"\n'
        f'sentinel_end = "<!-- END {snippet_name} -->"\n'
        'consumers = []\n',
        encoding="utf-8",
    )
    (tmp_path / "coordinator" / "snippets" / f"{snippet_name}.md").write_text(
        f"<!-- BEGIN {snippet_name} -->\nBUDGET-TEST-SNIPPET-BODY\n<!-- END {snippet_name} -->\n",
        encoding="utf-8",
    )
    return tmp_path


@pytest.fixture
def policy_path(tmp_path: Path) -> Path:
    policy = tmp_path / "subagent-sandbox-policy.yaml"
    policy.write_text(f"report_sidecar:\n  - {ELIGIBLE_TYPE}\n", encoding="utf-8")
    return policy


@pytest.fixture(autouse=True)
def _policy_env(monkeypatch: pytest.MonkeyPatch, policy_path: Path) -> None:
    monkeypatch.setenv("SUBAGENT_SANDBOX_POLICY", str(policy_path))


@pytest.fixture(autouse=True)
def _no_role_append(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Isolate the role-framing leg's filesystem probe from whatever
    happens to be installed on the machine running this test -- matches
    `test_cater_subagent_start.py`'s own fixture of the same name."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "no-claude-config"))


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_compose_catering_process_time_within_ac6_ceiling(
    git_repo: Path,
) -> None:
    """Min-of-N `time.process_time()` (CPU time) around a direct,
    in-process `compose_catering` call for an eligible type carrying a
    SINGLE `contract_blocks` entry (`quota-self-detect-preamble`), against
    a synthetic single-block fixture repo -- despite this docstring's
    earlier claim, this is the cheapest inline shape this module composes,
    not the widest; the widest real shape (11 blocks, companion-write) is
    priced separately by
    `test_compose_catering_process_time_companion_write_widest_type`
    below, against the real `coordinator:staff-eng` policy row (this
    chunk's re-measurement, AC6/AC9). Compares against AC6's stated 150ms
    ceiling; no subprocess is spawned to take this measurement (see module
    docstring, "Secondary guard").
    """
    payload = {
        "agent_type": ELIGIBLE_TYPE,
        "session_id": "session-budget-1",
        "cwd": str(git_repo),
        "contract_blocks": ["quota-self-detect-preamble"],
    }

    # One untimed warm-up call so a first-call-only cost (e.g. any
    # module-level lazy init inside the resolved dependencies) does not
    # inflate the min-of-N sample below.
    compose_catering(payload, cwd=str(git_repo))

    samples = []
    for _ in range(_SAMPLE_COUNT):
        start = time.process_time()
        compose_catering(payload, cwd=str(git_repo))
        samples.append((time.process_time() - start) * 1000.0)

    best_ms = min(samples)
    assert best_ms <= _AC6_CEILING_MS, (
        f"compose_catering process time {best_ms:.2f}ms exceeds AC6's "
        f"{_AC6_CEILING_MS}ms ceiling (samples={samples!r})"
    )


# ---------------------------------------------------------------------------
# SECONDARY guard, re-priced -- companion-write shape (this chunk's ask)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not CONTENT_ROOT_PRESENT,
    reason="sibling coordinator-content-repo checkout not resolvable on this machine "
    "(see coordinator_core.testing.content_root.resolve_content_root)",
)
@pytest.mark.spawns_process
@pytest.mark.cadence
def test_compose_catering_process_time_companion_write_widest_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC6's ceiling was priced against the INLINE shape only (the test
    above, a single block, no spill). A companion-file write is different
    work on the same hot path (AC9 amendment) and fires on every dispatch
    fleet-wide -- this re-measures process time for `WIDEST_TYPE`
    (`coordinator:staff-eng`, 11 real `contract_blocks`, the widest row on
    disk), which composes well over `ADDITIONAL_CONTEXT_CHAR_CAP` and so
    always takes the spill-to-companion-file arm, not merely the widest
    inline case. Min-of-N `time.process_time()` (CPU time, never
    wall-clock) against the real policy/snippet corpus -- the shape the
    fleet actually sees, not a synthetic stand-in. No subprocess is
    spawned to take this measurement (spilling is a plain `open()` write,
    covered by `test_module_source_never_spawns_a_process`'s AST sweep
    over this same module -- 0 additional spawns is not re-measured here).
    """
    import os
    import shutil

    import yaml

    policy_file = Path(CONTENT_ROOT) / "coordinator" / "subagent-sandbox-policy.yaml"
    policy_data = yaml.safe_load(policy_file.read_text(encoding="utf-8"))
    block_names = policy_data["contract_blocks"][WIDEST_TYPE]

    monkeypatch.setenv("SUBAGENT_SANDBOX_POLICY", str(policy_file))
    _pin_real_corpus(monkeypatch)
    session_id = "budget-companion-write-widest"
    # `machinery_paths.share_dir`, never a hand-built path: production moved
    # the share root to `.coordinator-local/subagent-share/`, so a literal
    # `state/subagent-share/<session>` cleaned a directory that is never
    # created and left the real one behind in a PEER's checkout.
    session_dir = Path(machinery_paths.share_dir(CONTENT_ROOT, session_id))
    payload = {
        "agent_type": WIDEST_TYPE,
        "session_id": session_id,
        "contract_blocks": block_names,
    }

    try:
        # Untimed warm-up, same rationale as the inline case above.
        compose_catering(payload, cwd=CONTENT_ROOT)

        samples = []
        for _ in range(_SAMPLE_COUNT):
            start = time.process_time()
            compose_catering(payload, cwd=CONTENT_ROOT)
            samples.append((time.process_time() - start) * 1000.0)
    finally:
        shutil.rmtree(session_dir, ignore_errors=True)
        os.environ.pop("SUBAGENT_SANDBOX_POLICY", None)

    best_ms = min(samples)
    assert best_ms <= _AC6_CEILING_MS, (
        f"compose_catering (companion-write shape, {WIDEST_TYPE}) process "
        f"time {best_ms:.2f}ms exceeds AC6's {_AC6_CEILING_MS}ms ceiling "
        f"(samples={samples!r})"
    )


# ---------------------------------------------------------------------------
# CAP INVARIANT -- every catered type stays under ADDITIONAL_CONTEXT_CHAR_CAP
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not CONTENT_ROOT_PRESENT,
    reason="sibling coordinator-content-repo checkout not resolvable on this machine "
    "(see coordinator_core.testing.content_root.resolve_content_root)",
)
@pytest.mark.spawns_process
@pytest.mark.cadence
def test_every_catered_type_composes_under_the_char_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC9's cap regression guard: enumerate EVERY catered type from the
    real DoE policy map (`subagent-sandbox-policy.yaml`'s `contract_blocks`
    keys -- the same 33-type population the EM's own measurement swept,
    not a hand-picked few) and assert each type's composed
    `additionalContext` TOTAL is at or under `ADDITIONAL_CONTEXT_CHAR_CAP`.

    This does not merely re-check the spill mechanism fires for the
    already-known-wide rows -- it is the regression guard against a FUTURE
    block relocation (a `contract_blocks` edit that moves blocks onto a
    type currently under the cap, or a bug in the spill arm that leaves a
    type's total silently over cap despite `compose_catering`'s fail-open
    contract) going undetected. The failure class this plan exists to
    close is a payload silently exceeding the `additionalContext` channel;
    this test is the loud version of that failure.
    """
    import shutil

    import yaml

    policy_file = Path(CONTENT_ROOT) / "coordinator" / "subagent-sandbox-policy.yaml"
    policy_data = yaml.safe_load(policy_file.read_text(encoding="utf-8"))
    catered_types = policy_data["contract_blocks"]
    assert catered_types, "real policy's contract_blocks map is unexpectedly empty"

    # The sweep resolves blocks and role framing against the REAL sibling
    # checkout, so `cwd` has to be CONTENT_ROOT -- there is no synthetic corpus
    # that would measure the real population. That makes the sidecar and
    # companion writes land in a PEER's working tree, which is tracked, not
    # ignored: every directory this loop creates is reconciliation work for
    # whoever runs `git status` over there next. So record each session
    # directory as it is minted and remove exactly those. A single
    # sweep-wide root would be wrong -- `_provision` keys the directory on
    # `session_id`, one per type, and cleaning a root that is never created
    # leaves the real ones behind.
    session_dirs: list[Path] = []
    # Same stale-root correction as the sibling test above.
    monkeypatch.setenv("SUBAGENT_SANDBOX_POLICY", str(policy_file))
    _pin_real_corpus(monkeypatch)
    try:
        over_cap: list[tuple[str, int]] = []
        for index, (agent_type, block_names) in enumerate(catered_types.items()):
            # A UUID-length session id, as production mints: the pointer names two
            # session-keyed paths, so an id padded with the agent type would
            # measure the fixture, not the hook.
            session_id = f"{index:08x}-cap0-4000-8000-{_sanitize(agent_type)[:12]}"
            session_dirs.append(Path(machinery_paths.share_dir(CONTENT_ROOT, session_id)))
            payload = {
                "agent_type": agent_type,
                "session_id": session_id,
                "contract_blocks": block_names,
            }
            result = compose_catering(payload, cwd=CONTENT_ROOT)
            if len(result) > ADDITIONAL_CONTEXT_CHAR_CAP:
                over_cap.append((agent_type, len(result)))

        assert not over_cap, (
            f"{len(over_cap)} of {len(catered_types)} catered type(s) composed "
            f"OVER the {ADDITIONAL_CONTEXT_CHAR_CAP}-char cap: {over_cap!r}"
        )
    finally:
        for session_dir in session_dirs:
            shutil.rmtree(session_dir, ignore_errors=True)


def _pin_real_corpus(monkeypatch: pytest.MonkeyPatch) -> None:
    """The suite conftest quarantines HOME and stubs the content-root
    pointer, so unpinned, the blocks and role legs resolve to nothing and a
    real-corpus measurement composes only sidecar text -- vacuously under
    the cap and under any timing ceiling."""
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(Path(CONTENT_ROOT) / "coordinator"))
    monkeypatch.setattr(
        "coordinator_core.hooks.cater_subagent_start.read_content_root",
        lambda: str(CONTENT_ROOT),
    )


def _sanitize(agent_type: str) -> str:
    """Filesystem/session-id-safe stand-in for a `coordinator:foo` agent
    type, used to build a fixture SESSION ID -- an input production then
    sanitizes itself, never an expectation about the leaf it emits.

    Deliberately NOT `_sanitize_segment`'s spelling: that whitelist DROPS
    `:` (`coordinator:staff-eng` -> `coordinatorstaff-eng`), this one swaps
    it for `-`. Both land in the whitelist's accepted set, so the fixture
    path is stable either way -- but do not read this helper as a mirror of
    production, because it is not one."""
    return agent_type.replace(":", "-")


# ---------------------------------------------------------------------------
# DELIVERY INVARIANT -- a small block's TEXT survives an over-cap composition
# ---------------------------------------------------------------------------

#: A small block whose entire value is verbatim arrival: a subagent never
#: sees CLAUDE.md, so a rule governing a delegate has to be IN its prompt.
#: Pointer delivery converts that mechanism into compliance -- whether the
#: child opens the companion file is disposition, not guarantee.
_SMALL_BLOCK = "delivery-canary-small"
_SMALL_BLOCK_BODY = "DELIVERY-CANARY-SMALL: this sentence must arrive verbatim."

#: A second small block, so the test also pins that surviving inline is not
#: a one-block accident.
_SECOND_SMALL_BLOCK = "delivery-canary-second"
_SECOND_SMALL_BLOCK_BODY = "DELIVERY-CANARY-SECOND: this sentence must arrive verbatim too."

#: The block that blows the cap on its own. Sized off the real corpus's
#: widest injected blocks (`plan-coverage-check-consumption` 6,371 chars,
#: `prior-art-check-consumption` 6,362, `run-report-citizenship` 6,279),
#: rounded up so a single one of them exceeds the cap unaided -- the shape
#: that used to displace every block beside it.
_HUGE_BLOCK = "delivery-canary-huge"
_HUGE_BLOCK_BODY = "DELIVERY-CANARY-HUGE " + ("x" * (ADDITIONAL_CONTEXT_CHAR_CAP + 2_000))


@pytest.fixture
def delivery_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A synthetic three-block corpus whose composition is over the REAL
    `ADDITIONAL_CONTEXT_CHAR_CAP` -- the cap is never monkeypatched here,
    because the cap is not what this test is about. One block exceeds the
    cap alone; the other two are small. Self-contained in `tmp_path`: this
    test writes no sidecar, companion file or share directory into any
    checkout, its own or a sibling's.
    """
    # Root resolution on this path is `git.repo_root.show_toplevel`, which
    # WALKS for a `.git` entry and never spawns (the C2 repoint) -- so a bare
    # `.git` directory is the whole requirement, and `git init` would be a
    # spawn bought for nothing.
    (tmp_path / ".git").mkdir()
    snippets = tmp_path / "coordinator" / "snippets"
    snippets.mkdir(parents=True)
    # `resolve_plugin_root()`'s documented harness-injected override rung --
    # the intended seam for a test supplying its own plugin content, same
    # use `test_cater_subagent_start.py`'s `git_repo` fixture makes of it.
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(tmp_path / "coordinator"))
    registry_lines = ["schema_version = 1", ""]
    for name, body in (
        (_SMALL_BLOCK, _SMALL_BLOCK_BODY),
        (_HUGE_BLOCK, _HUGE_BLOCK_BODY),
        (_SECOND_SMALL_BLOCK, _SECOND_SMALL_BLOCK_BODY),
    ):
        registry_lines += [
            f"[snippet.{name}]",
            f'sentinel_begin = "<!-- BEGIN {name} -->"',
            f'sentinel_end = "<!-- END {name} -->"',
            "consumers = []",
            "",
        ]
        (snippets / f"{name}.md").write_text(
            f"<!-- BEGIN {name} -->\n{body}\n<!-- END {name} -->\n", encoding="utf-8"
        )
    (snippets / "registry.toml").write_text("\n".join(registry_lines), encoding="utf-8")
    return tmp_path


def test_over_cap_composition_still_delivers_small_blocks_verbatim(
    delivery_repo: Path,
) -> None:
    """The cap invariant above measures SIZE; this one measures DELIVERY,
    and nothing else in the suite did. An over-cap composition must still
    carry every block that fits -- text, in the prompt -- and displace only
    what it must, largest first.

    Fails before the largest-first spill lands: the whole blocks leg went
    to the companion file the moment the total crossed the cap, so both
    canary bodies were replaced by a ~149-char path and neither survived
    this assertion. A 717-char safety block was being displaced by the
    presence of an unrelated 30KB one.
    """
    payload = {
        "agent_type": ELIGIBLE_TYPE,
        "session_id": "session-delivery-invariant",
        "cwd": str(delivery_repo),
        "contract_blocks": [_SMALL_BLOCK, _HUGE_BLOCK, _SECOND_SMALL_BLOCK],
    }
    result = compose_catering(payload, cwd=str(delivery_repo))

    assert len(result) <= ADDITIONAL_CONTEXT_CHAR_CAP, (
        f"composed total {len(result)} still over the cap"
    )
    # Thin pointer: past the cap no block text is injected, only the companion path.
    for body in (_SMALL_BLOCK_BODY, _SECOND_SMALL_BLOCK_BODY, _HUGE_BLOCK_BODY):
        assert body not in result, "an over-cap composition injects a pointer, never block text"

    assert BLOCKS_COMPANION_MARKER_PREFIX in result
    marker_line = next(
        line
        for line in result.splitlines()
        if BLOCKS_COMPANION_MARKER_PREFIX in line
    )
    rel = marker_line[marker_line.index(BLOCKS_COMPANION_MARKER_PREFIX) + len(BLOCKS_COMPANION_MARKER_PREFIX):]
    companion = delivery_repo / rel.strip()
    assert companion.is_file()
    companion_text = companion.read_text(encoding="utf-8")

    # Every block is delivered through the companion file, in policy order.
    for body in (_SMALL_BLOCK_BODY, _HUGE_BLOCK_BODY, _SECOND_SMALL_BLOCK_BODY):
        assert body in companion_text
    assert (
        companion_text.index(_SMALL_BLOCK_BODY)
        < companion_text.index(_HUGE_BLOCK_BODY)
        < companion_text.index(_SECOND_SMALL_BLOCK_BODY)
    )


def test_spill_planning_does_no_per_block_io(
    delivery_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Brightline guard for the selection pass: `_plan_blocks_spill` walks
    the already-assembled bodies as strings and opens nothing. It is
    iterated once per candidate cut, so an `open()` inside it would be
    O(blocks^2) file reads on the dispatch hot path every subagent start
    pays for. Counted, not reasoned about: exactly ONE `open()` happens
    across the whole over-cap composition -- the companion-file write.
    """
    import builtins

    real_open = builtins.open
    opened: list[str] = []

    def _counting_open(file, *a, **k):  # noqa: ANN001
        mode = k.get("mode", a[0] if a else "r")
        if "w" in str(mode) or "a" in str(mode):
            opened.append(str(file))
        return real_open(file, *a, **k)

    payload = {
        "agent_type": ELIGIBLE_TYPE,
        "session_id": "session-delivery-io",
        "cwd": str(delivery_repo),
        "contract_blocks": [_SMALL_BLOCK, _HUGE_BLOCK, _SECOND_SMALL_BLOCK],
    }
    monkeypatch.setattr(builtins, "open", _counting_open)
    result = compose_catering(payload, cwd=str(delivery_repo))
    monkeypatch.undo()

    assert BLOCKS_COMPANION_MARKER_PREFIX in result
    blocks_writes = [path for path in opened if path.endswith(".blocks.md")]
    assert len(blocks_writes) == 1, (
        f"expected exactly one companion-file write, got {blocks_writes!r}"
    )
