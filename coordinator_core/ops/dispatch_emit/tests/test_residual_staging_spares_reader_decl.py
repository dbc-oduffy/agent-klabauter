from coordinator_core.ops.dispatch_emit import ask_compose as ac

_PATH = "/state/warp/warp-2026-12-10-addon-3a-v3-complaint-fixes-183989-20261210T174304-95a72a/prompts/"
_BODY = "Run the review of every changed file and report each finding with its path. " * 2


def _script() -> str:
    return (
        f"// {ac.ASK_MANIFEST_MARKER}\n"
        f"const _readStagedPrompt = (n) => _PF1 + '{_PATH}' + n + '.md in full';\n"
        f"const brief = '{_BODY}';\n"
    )


def _stager(name: str, text: str) -> str:
    return "_readStagedPrompt('p-staged')"


def test_residual_staging_never_stages_the_staged_prompt_readers_own_declaration():
    out = ac._stage_residual_runs(_script(), _stager)
    decl = next(line for line in out.splitlines() if line.startswith("const _readStagedPrompt"))
    assert decl == f"const _readStagedPrompt = (n) => _PF1 + '{_PATH}' + n + '.md in full';"
    assert "_readStagedPrompt('p-staged')" in next(line for line in out.splitlines() if line.startswith("const brief"))
