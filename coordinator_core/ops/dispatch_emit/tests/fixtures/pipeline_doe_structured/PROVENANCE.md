# pipeline_doe_structured fixture provenance

`pipelines/deep-research/structured.manifest.yaml` and the six `structured-*-prompt-template.md`
files are byte copies of coordinator-content-repo `coordinator/pipelines/deep-research/` at coordinator-content-repo `72a72fb29d`
(last commit touching the manifest). They pin DoE's schema dialect (`phase`, `max_concurrent`, inline
`schema`, `subjects_mode`) so the route is exercised without DoE's tree. `scripts/coverage_crossref.py`
is a presence stub: the coverage template names it and the emit requires it in the content root.
Re-copy them when DoE changes the manifest; `test_pipeline_doe_manifests.py` compares them against
DoE's tree when it is present.
