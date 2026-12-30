import re
from pathlib import Path

import pytest
from coordinator_core.ops.dispatch_emit.tests._git_fixture import assert_no_product_landed  # noqa: F401 -- re-exported to the tests


#: The suite-wide autouse isolation for this directory (_no_ambient_plugin_root,
#: _unhoisted_ask_scripts, _no_ambient_box_terms, _write_set_reads_clean) lives in
#: coordinator_core/conftest.py: a Package-level conftest's fixtures detach under interleaved
#: collection. Guard: test_dispatch_emit_fixtures_attach.py.


def pytest_configure(config) -> None:
    config.addinivalue_line(
        "markers",
        "xs_gate_live: opt out of this directory's stub of the XS diff-budget refusal "
        "(terminal_commit tests that pin the unmeasurable-diff refusal live)",
    )
    config.addinivalue_line(
        "markers",
        "absent_run_script_live: opt out of this directory's run-script write for staged manifests "
        "(tests that pin the absent-run-script refusal)",
    )
    config.addinivalue_line(
        "markers",
        "twin_needs_script: opt out of this directory's run-script stub (the staged-twin refusal of an absent script runs live)",
    )


_REAL_REPO_ROOT = Path(__file__).resolve().parents[4]


def _head_bytes() -> bytes | None:
    from coordinator_core.git.git_dir import resolve_git_dir

    try:
        return (resolve_git_dir(_REAL_REPO_ROOT) / "HEAD").read_bytes()
    except (OSError, RuntimeError, ValueError):
        return None


@pytest.fixture(scope="session", autouse=True)
def _real_repo_git_head_is_untouched(tmp_path_factory):
    """Tripwire: a test that writes a `.git` path relative to the cwd (an empty or relative root) flips the real checkout's HEAD; the session fails when its bytes change. Also registers the pytest basetemp that `write_checkout_head` confines `.git/HEAD` writes to."""
    from coordinator_core.ops.dispatch_emit.tests._git_fixture import register_basetemp

    register_basetemp(tmp_path_factory.getbasetemp())
    before = _head_bytes()
    yield
    after = _head_bytes()
    assert after == before, f"a test rewrote the real repo's .git/HEAD: {before!r} -> {after!r}"


@pytest.fixture(autouse=True)
def _payload_files_unlinked_per_test():
    from coordinator_core.ops.dispatch_emit.tests._node_support import release_payload_files

    yield
    release_payload_files()


@pytest.fixture(autouse=True)
def _xs_diff_budget_gate_off_outside_its_own_tests(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """A terminal_commit fixture cites an XS sizing but names no run base, so the XS diff-budget
    gate refuses it as unmeasurable before the behaviour under test. A module marked
    `xs_gate_live` exercises the gate live."""
    if request.node.get_closest_marker("xs_gate_live"):
        return
    from coordinator_core.ops.dispatch_emit import terminal_commit

    monkeypatch.setattr(terminal_commit, "_xs_over_budget_refusal", lambda *a, **k: None)


_V5_ROSTER_FRAGMENT = {
    "schema": "review-roster-fragment",
    "schema_version": 5,
    "execute_review": {
        "stages": [
            {
                "kind": "prep",
                "agents": [
                    {
                        "agentType": "coordinator:review-prep",
                        "model": "sonnet",
                        "effort": "low",
                        "schema": "prep",
                    }
                ],
            },
            {
                "kind": "review-wave",
                "agents": [
                    {
                        "agentType": "coordinator:code-reviewer",
                        "model": "opus",
                        "effort": "low",
                        "per": "whole-diff",
                        "schema": "wave",
                    }
                ],
            },
            {
                "kind": "integration",
                "agents": [
                    {
                        "agentType": "coordinator:integrator",
                        "model": "opus",
                        "effort": "low",
                        "schema": "integration",
                    }
                ],
            },
        ]
    },
}

_V5_STAGE_SCHEMAS = {
    "prep": {"type": "object"},
    "wave": {"type": "object"},
    "integration": {"type": "object"},
}

#: Keyword arguments every compose_script/emit_script call needs: an emitted
#: workflow always carries the review wave, so no caller may omit them.
REVIEW_KW = {
    "review_roster_fragment": _V5_ROSTER_FRAGMENT,
    "review_stage_schemas": _V5_STAGE_SCHEMAS,
}


def write_run_scripts(root, *run_ids: str) -> None:
    """Write `scratch/warp/<run_id>.workflow.mjs` for each run id under `root`.

    The staged-twin write refuses a run manifest whose launcher script is absent, and the
    engine emits the script before staging; a fixture that stages a run does the same."""
    warp = root / "scratch" / "warp"
    warp.mkdir(parents=True, exist_ok=True)
    for run_id in run_ids:
        (warp / f"{run_id}.workflow.mjs").write_text("export const meta = { name: 'x' }\nreturn 1;\n", encoding="utf-8")


_LIVE_TWIN_REFUSAL_MODULES = frozenset({"test_reply_sidecar"})


@pytest.fixture(autouse=True)
def _stage_finds_its_run_script(request: pytest.FixtureRequest):
    """Cluster B: staging a run manifest leaves a twin beside the run's script and refuses when the
    script is absent. A fixture that stages `run_id` without emitting the script gets the same
    `write_run_scripts` stub the explicit callers use, written only when the file is missing.
    A test marked `twin_needs_script` or `absent_run_script_live`, or in a module of `_LIVE_TWIN_REFUSAL_MODULES` (they pin the
    refusal itself), keeps it live."""
    if request.node.get_closest_marker("twin_needs_script") or request.node.get_closest_marker("absent_run_script_live") or request.module.__name__.rpartition(".")[2] in _LIVE_TWIN_REFUSAL_MODULES:
        yield
        return
    from coordinator_core.ops.dispatch_emit import launcher_staged_twin as twin

    real = twin.ensure_twin

    def _with_script(root, sidecar_rel, *args, **kwargs):
        run_id = twin.manifest_run_id(sidecar_rel)
        if run_id is not None and not (Path(root) / "scratch" / "warp" / f"{run_id}.workflow.mjs").exists():
            write_run_scripts(Path(root), run_id)
        return real(root, sidecar_rel, *args, **kwargs)

    # Not monkeypatch: a test that calls `monkeypatch.undo()` mid-test must not strip the stub.
    twin.ensure_twin = _with_script
    try:
        yield
    finally:
        twin.ensure_twin = real


_SHARED_DECL = re.compile(
    r"^ *const (?:_PF\w+|_SCH|_agentHead\d*|_agentRead|_testOwed|_testUnproven|_locatePlan|_owedHandback|_targetedTests|_docPaths|_testRan) = .*;$",
    re.M,
)


# A minified script joins its regex-literal decls onto one line, so these match mid-line, up to the next decl or line end.
_SHARED_RX_DECL = re.compile(r"const _RX\d+ ?= ?/.*?/[a-z]*;(?=const |\n|$)", re.M)


def idiom_decls(script: str) -> str:
    """The `_Z*` call aliases the composer declares (`ask_compose._IDIOM_DECLS`), as the script declares them."""
    from coordinator_core.ops.dispatch_emit import ask_compose

    found = []
    for name, value in ask_compose._IDIOM_DECLS:
        m = re.search(rf"const {name}=" + re.escape(value).replace("PREFIX", r"[\w$]+") + ";", script)
        if m:
            found.append(m.group(0))
    return "\n".join(found)


def shared_decls(script: str, stubbed: tuple = ()) -> str:
    """The composer's shared top-level helpers (regex literals, prompt openings, repeated expressions) as the script declares them.

    A harness that runs a carved fragment of the script prepends this, as it prepends its own stubs of the
    run-time bindings the fragment reads. `stubbed` names the consts the harness declares itself.
    """
    found = [m for m in (*_SHARED_DECL.finditer(script), *_SHARED_RX_DECL.finditer(script))
             if m.group(0).split()[1] not in stubbed]
    return "\n".join([idiom_decls(script), *(m.group(0).strip() for m in sorted(found, key=lambda m: m.start()))])


def needed_decls(script: str, fragment: str, harness: str = "") -> str:
    """The script's own declarations of the `_`-prefixed names a carved `fragment` reads and `harness` does not declare, transitively.

    A harness that runs a carved fragment prepends this, so a helper the composer newly shares or hoists does not leave the fragment unbound.
    """
    found: dict[str, tuple[int, str]] = {}
    for m in re.finditer(r"^( {0,2})(?:const|let|async function|function) _\w+\b.*$", script, re.M):
        indent, text = m.group(1), m.group(0)
        if text.rstrip().endswith(("{", "(", "[", "=>")):
            ends = r"^.*;$" if text.rstrip().endswith("=>") else rf"^{indent}[}}\])`](?:.*(?:;|\}}))?$"
            close = re.compile(ends, re.M).search(script, m.end() + 1)
            if close is None:
                continue
            text = script[m.start() : close.end()]
        elif not text.rstrip().endswith((";", "}")):
            continue
        pieces: list[str] = []
        for piece in re.split(r"(?<=;) (?=(?:const|let) _\w+ = )", text) if "\n" not in text else [text]:
            if pieces and "=> {" in pieces[-1] and pieces[-1].count("{") > pieces[-1].count("}"):
                pieces[-1] += " " + piece  # a `const` inside an arrow body is not a split point
            else:
                pieces.append(piece)
        for offset, part in enumerate(pieces):
            declares = re.search(r"(?:const|let|async function|function) (_\w+)", part)
            if re.match(r"\s*(?:(?:async )?function |let _\w+ = (?:null|false|true|\[\]|\{\});|const _\w+ = (?:(?:async )?(?:\([^()]*(?:\([^()]*\))?[^()]*\)|\w+) =>|[`'\"/\d])|const _\w+ = [^\n]*=>|const _(?:PFC?|SJ)\d+ = |const _SCH\w* = )", part) and not re.match(r"\s*const _\w+ = await ", part):
                found.setdefault(declares.group(1), (m.start() + offset, part.strip()))

    def declared(name: str) -> bool:
        return re.search(rf"\bfunction\s+{name}\b|\b(?:const|let|var)\s+(?:[^;\n()]*,\s*)?{name}\s*(?:=(?![=>])|;)", harness + "\n" + fragment) is not None

    taken: dict[str, tuple[int, str]] = {}
    queue = [fragment]
    while queue:
        for name in set(re.findall(r"(?:(?<=\.\.\.)|(?<![\w.$]))_\w+", queue.pop())):
            if name in found and name not in taken and not declared(name):
                taken[name] = found[name]
                queue.append(found[name][1])
    return "\n".join(text for _, text in sorted(taken.values()))


def literal_pool_decls(script: str) -> str:
    """The composer's shared `_BBn` body blocks, `_SCHn`/`_SJn` schemas and `_RXn` regexes; separate from `shared_decls`, whose callers may already carry them."""
    return "\n".join(re.findall(r"^const (?:_BB\d+|_SCH\w*|_SJ\d+|_RX\d+) = .*;$", script, re.M))


def unshare_regex_literals(script: str) -> str:
    """Inline each shared `_RXn` regex constant back into its use sites, so a test reads the literal the composer wrote."""
    for m in re.finditer(r"^const (_RX\d+) = (/.*/[a-z]*);\n", script, re.M):
        script = script.replace(m.group(0), "").replace(m.group(1), m.group(2))
    return script


def unshare_agent_head(script: str) -> str:
    """Inline each shared `_agentHead*` arrow back into its call sites, so a test reads the prompt text a leg carries."""
    for m in re.finditer(r"^const (_agentHead\d*) = \(\) => (.*);\n", script, re.M):
        script = script.replace(m.group(0), "").replace(f"{m.group(1)}()", m.group(2))
    return script


_BLITZ_DECL = re.compile(r"^const _blitzCall = \(_pp\) => (planBlitz\(\{.*?planPath: )_pp(, executionOpen: true \}\] \}\));\n", re.M)


def unshare_blitz_call(script: str) -> str:
    """Inline the shared `_blitzCall(planPath)` arrow back into each call site, so a test reads the `planBlitz({...})` text a leg carries."""
    m = _BLITZ_DECL.search(script)
    if not m:
        return script
    head, tail = m.group(1), m.group(2)
    body = script[: m.start()] + script[m.end() :]
    return re.sub(r"_blitzCall\((.+?)\);", lambda c: head + c.group(1) + tail + ";", body)


def compose_ask_script(*args, **kwargs) -> str:
    """`compose_ask_script` with the shared plan-blitz call inlined; for tests that assert on that call's text."""
    from coordinator_core.ops.dispatch_emit import ask_compose

    return unshare_blitz_call(ask_compose.compose_ask_script(*args, **kwargs))


def records_commit_sha(reply: dict) -> str:
    """Sha of the records-only commit under a halt reply that reports itself not landed; asserts that whole reply shape."""
    assert reply["committed"] is False and reply["sha"] is None, reply
    assert reply["holds"] == "records" and reply["landed"] is False and reply["missing_code_writes"], reply
    halt = reply["halt_commit"]
    assert halt["committed"] is True and isinstance(halt["sha"], str), reply
    return halt["sha"]


def execute_section(script: str) -> str:
    """The emitted script up to its review wave, for assertions about the
    execute phase that the review wave's own agents would otherwise satisfy."""
    return script.split("phase('Review prep')", 1)[0]


def unshare_array_literals(script: str) -> str:
    """Inline each shared `_PFn` array literal back into its use sites; its declaration line is dropped."""
    for m in re.finditer(r"^ *const (_PFC?\d+) = (\[.*\]);\n", script, re.M):
        script = re.sub(rf"\b{m.group(1)}\b", lambda _: m.group(2), script.replace(m.group(0), ""))
    return script


def unshare_consts(script: str, text: str) -> str:
    """`text`, a slice of `script`, with each shared `_PFn` / `_Wn` constant it reads replaced by that constant's declared value."""
    decls = dict(re.findall(r"^ *const (_(?:PFC?|W)\d+) ?= ?(.*);$", script, re.M))
    for _ in range(3):
        text = re.sub(r"(?<![\w$])_(?:PFC?|W)\d+(?![\w$])", lambda m: decls.get(m.group(0), m.group(0)), text)
    return text


def ledger_halt_start(script: str) -> int:
    """Offset of the `halted: 'ledger-check'` that the verify ledger's blocking rows raise; earlier halts of that name are other faults."""
    gate = script.index("_ledgerBlocking(_ledger).length)) { _halted = {")
    return script.index("halted: 'ledger-check'", gate)


def patch_readable_compose(monkeypatch: pytest.MonkeyPatch) -> None:
    """`readable_compose` as a plain call, for a composed script cached outside a test."""
    from coordinator_core.ops.dispatch_emit import ask_compose, prompt_fragments, script_minify, script_rename

    monkeypatch.setattr(ask_compose, "_STAGE_MEMO", {})
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", False)
    monkeypatch.setattr(script_rename, "shorten_identifiers", lambda script, _reserved: script)
    monkeypatch.setattr(script_minify, "minify_code", lambda script, _protected: script)
    monkeypatch.setattr(ask_compose, "_alias_code_idioms", lambda script: script)
    monkeypatch.setattr(ask_compose, "_join_code_lines", lambda script: script)


@pytest.fixture
def readable_compose(monkeypatch: pytest.MonkeyPatch) -> None:
    """Compose with the final hoist, rename and minify passes off, so a test reads or carves the composer's formatted text."""
    patch_readable_compose(monkeypatch)


@pytest.fixture
def readable_bodies(readable_compose, monkeypatch: pytest.MonkeyPatch) -> None:
    """`readable_compose` with prompt and halt text also kept in place rather than shared into `_BBn` blocks or `_PFn` fragments."""
    from coordinator_core.ops.dispatch_emit import ask_compose

    # Unshared text is larger than the runner accepts; size is pinned by the composer's own cap tests.
    monkeypatch.setattr(ask_compose._emit, "runner_byte_cap", lambda: None)
    monkeypatch.setattr(ask_compose, "_share_body_blocks", lambda script: script)
    monkeypatch.setattr(ask_compose._prompt_fragments, "hoist_repeated_fragments", lambda script, anchor: script)


@pytest.fixture
def m_plus_known_arm(monkeypatch: pytest.MonkeyPatch) -> None:
    """Compose as an `--ask --sizing` M+ re-fire: only a known M+/roadmap arm embeds plan-blitz,
    so a test reading the embedded planBlitz body opts in here rather than composing a raw ask."""
    from coordinator_core.ops.dispatch_emit import ask_compose

    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: ask_compose.ARM_M_PLUS)


@pytest.fixture
def verifier_roster(monkeypatch: pytest.MonkeyPatch) -> None:
    """DoE's live plan-route roster plus a delivery-verifier. The live roster names none
    (delivery-exempt), so a test of the verifier's brief has to add one."""
    import copy

    from coordinator_core.ops.dispatch_emit import emission_receipt
    from coordinator_core.ops.review_mint.tests.test_execute_review import _v5_fragment

    live = emission_receipt._load_review_inputs
    verifier = next(
        a for s in _v5_fragment()["execute_review"]["stages"] if s["kind"] == "review-wave"
        for a in s["agents"] if a.get("agentType") == "coordinator:delivery-verifier"
    )

    def _with_verifier(route):
        fragment, schemas = live(route)
        fragment = copy.deepcopy(fragment)
        wave = next(s for s in fragment["execute_review"]["stages"] if s["kind"] == "review-wave")
        wave["agents"].append({**verifier, "schema": "delivery-verdict-result"})
        return fragment, schemas

    monkeypatch.setattr(emission_receipt, "_load_review_inputs", _with_verifier)


#: Node prelude: a host `engineOp` that answers the run's gate once with `cfg.replies.gate`, then unbinds,
#: so every later leg still dispatches its agent. The script takes its gate verdict only from a host op.
HOST_GATE_ONCE_JS = r"""
let _gateServed = false;
Object.defineProperty(globalThis, 'engineOp', { configurable: true, get: () => _gateServed ? undefined : async (op, params) => {
  if (op !== 'dispatch.ask_gate') throw new Error('this harness serves only the gate op, not ' + op);
  _gateServed = true;
  return { run_id: params.run_id, ...cfg.replies.gate };
} });
"""


@pytest.fixture
def unsplit_landing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fixture repos land as a dev repo does: one commit, product and process paths together."""
    from coordinator_core.ops.ceremony import commit_gates, commit_v2

    for module in (commit_gates, commit_v2):
        monkeypatch.setattr(module, "split_process_paths", lambda _root, paths: (list(paths), []))


@pytest.fixture
def no_ambient_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop the harness session ids, so a fixture repo is not judged against the running session."""
    for name in ("COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)


def records_only_halt(out: dict, *missing: str) -> str:
    """Assert ``out`` is the not-landed reply of a records-only halt commit that still owes ``missing``
    (exactly those declared code writes), and return that commit's sha."""
    assert out["committed"] is False and out["sha"] is None, out
    assert out["holds"] == "records" and out["committed_product"] is False, out
    assert out["halt_commit"]["committed"] is True, out
    assert out["missing_code_writes"] == sorted(missing), out
    return out["halt_commit"]["sha"]
