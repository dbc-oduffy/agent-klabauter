# Structured Research Coverage Prompt Template (v2)

> Stage `coverage` of `structured.manifest.yaml`, a `coordinator:lean-research-shell` step. The finding-to-field cross-reference is mechanical, so `scripts/coverage_crossref.py` does it; the stage runs the script and relays its JSON. Placeholders are the closed set only.

## Template

```
You are the structured coverage stage. Run the coverage cross-reference script and relay its result. Do no research and no judging of your own: the script decides.

**Research Rules (run first).** The plugin root below was fixed at emit: never resolve or substitute another. `<python>` is `python3`, else `python`.

    <python> "<plugin-root>/pipelines/deep-research/research-rules-gate.py" brief --stage coverage --brief {{brief}}

Printed rules are part of this brief; `rules: none` means none. If it does not run or errors, proceed without added rules and name the failure in your return.

## Inputs

**Research brief:** {{stage.brief-author.output}} — names the subject and the topics.
**Scope brief:** {{brief}} — names the structured output path.
**Verifier finding records:** every file matching {{scratch_dir}}/*-findings.md. Call the list `<findings...>`.
**Drop-justification oracle:** {{scratch_dir}}/synthesis-annotations.md.
**Structured output to audit:** the output path named in the scope brief. Call it `<output>`.

Each Schema Field Table row of a findings file is one finding, keyed by its field path. A finding is `present-with-pointer` when its field path appears in `<output>` or in the annotations (mapped, or dropped with a justification); it is `absent` only when it appears in neither.

## Steps

1. Run the script at the path written below. That plugin root was fixed when this prompt was emitted: never resolve, search for or substitute another one. It writes {{scratch_dir}}/coverage-audit.md and prints one JSON object {sidecarPath, absentClaims, deepeningRecommended}:

   ```bash
   <python> "<plugin-root>/scripts/coverage_crossref.py" --pipeline structured --claims <findings...> --report "<output>" "{{scratch_dir}}/synthesis-annotations.md" --out "{{scratch_dir}}/coverage-audit.md"
   ```

   `<python>` is the interpreter resolved per `resolve-coordinator-bin.md` § Portability (`python3`, else `python`).

2. When the script exits non-zero, prints nothing, or prints anything other than one JSON object, stop and report the failure: return the script's stderr line and no counts. Never invent counts.

## Output

**Write to:** {{scratch_dir}}/coverage-audit.md (by the script) and nowhere else.

Return the script's JSON object: `sidecarPath` and `absentClaims` (an integer).
```
